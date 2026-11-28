"""
MIDI 编辑器-HZY
简谱 ⇄ MIDI 编辑器（基于 mido，tick 精确计时）

简谱语法：
  1-7      音名（0 休止）
  1.       低音
  1'       高音
  1/       八分音符
  1//      十六分音符
  1///     三十二分音符
  1////    六十四分音符
  1=       附点
  1-       二分音符（2拍）
  1---     全音符（4拍）
  1#       升号
  1^       降号
  _        连音线

文件：只处理 .mid/.midi
  保存时把每轨简谱原文写入该轨的 text 元事件
  打开时优先读 text，解析后与实际音符匹配则用原文，否则反写当前音轨
  未保存时标题显示 文件名[*]，保存成功后 [*] 消失
"""

import os
import time
import tempfile
import platform
import subprocess
import threading
import tkinter as tk
from tkinter import ttk,filedialog,messagebox
from dataclasses import dataclass,field
from typing import List,Optional

import mido

BASE_PITCH={'1':60,'2':62,'3':64,'4':65,'5':67,'6':69,'7':71}
APP_TITLE="MIDI 编辑器-HZY"
TPB=480  # ticks per beat

# ---------- 数据 ----------
@dataclass
class NoteEvent:
	pitch:int
	duration:float
	is_rest:bool=False

@dataclass
class Track:
	name:str="Track"
	program:int=0
	text:str=""
	notes:List[NoteEvent]=field(default_factory=list)

# ---------- 工具 ----------
def is_ascii(s:str)->bool:
	try:
		s.encode('ascii')
		return True
	except UnicodeEncodeError:
		return False

def ascii_name(name:str,fallback:str)->str:
	cleaned=''.join(c for c in name if ord(c)<128).strip()
	return cleaned or fallback

def safe_midi_name(name:str,fallback:str="Track")->str:
	if not name:
		return fallback
	try:
		name.encode('latin-1')
		return name
	except UnicodeEncodeError:
		cleaned=''.join(c if ord(c)<128 else '_' for c in name)
		return cleaned.strip('_') or fallback

# ---------- 简谱解析 ----------
def _tokenize(text:str)->List[str]:
	tokens,i,n=[],0,len(text)
	while i<n:
		ch=text[i]
		if ch=='_':
			tokens.append('_')
			i+=1
		elif ch in '01234567':
			j=i+1
			while j<n and text[j] in ".'#^/-=":
				j+=1
			tokens.append(text[i:j])
			i=j
		else:
			i+=1
	return tokens

def _slash_count(tok:str)->int:
	"""统计 token 中连续的 '/' 个数（取最长的一段）"""
	best=cur=0
	for ch in tok:
		if ch=='/':
			cur+=1
			best=max(best,cur)
		else:
			cur=0
	return best

def _parse_token(tok:str)->Optional[NoteEvent]:
	if not tok or tok[0] not in '01234567':
		return None
	num=tok[0]
	rest=num=='0'

	sc=_slash_count(tok)
	if sc>=4:
		dur=0.0625
	elif sc==3:
		dur=0.125
	elif sc==2:
		dur=0.25
	elif sc==1:
		dur=0.5
	else:
		dur=1.0

	dot=tok.count('=')
	if dot:
		base=dur
		for d in range(dot):
			dur+=base/(2**(d+1))
	dur+=tok.count('-')

	semitone=tok.count('#')-tok.count('^')
	high=tok.count("'")
	low=tok.count('.')

	if rest:
		return NoteEvent(pitch=-1,duration=dur,is_rest=True)
	pitch=BASE_PITCH[num]+semitone+high*12-low*12
	return NoteEvent(pitch=pitch,duration=dur)

def parse_track(text:str,name="Track",program=0)->Track:
	tokens=_tokenize(text)
	notes,i=[],0
	while i<len(tokens):
		tok=tokens[i]
		if tok=='_':
			if notes and not notes[-1].is_rest and i+1<len(tokens):
				nxt=_parse_token(tokens[i+1])
				if nxt and not nxt.is_rest and nxt.pitch==notes[-1].pitch:
					notes[-1].duration+=nxt.duration
					i+=2
					continue
			i+=1
			continue
		n=_parse_token(tok)
		if n:
			notes.append(n)
		i+=1
	return Track(name=name,program=program,text=text,notes=notes)

# ---------- MIDI 写（mido,tick 精确） ----------
def build_mido(tracks:List[Track],bpm:int)->mido.MidiFile:
	mid=mido.MidiFile(ticks_per_beat=TPB)
	tempo=mido.MidiTrack()
	tempo.append(mido.MetaMessage('set_tempo',tempo=mido.bpm2tempo(bpm),time=0))
	tempo.append(mido.MetaMessage('end_of_track',time=0))
	mid.tracks.append(tempo)

	used=set()
	for idx,tr in enumerate(tracks):
		name=safe_midi_name(tr.name,f"TRK {idx+1}")
		base,k=name,1
		while name in used:
			k+=1
			name=f"{base}_{k}"
		used.add(name)

		mt=mido.MidiTrack()
		mt.append(mido.MetaMessage('track_name',name=name,time=0))
		mt.append(mido.Message('program_change',program=tr.program,channel=0,time=0))
		if tr.text:
			mt.append(mido.MetaMessage('text',text=tr.text,time=0))

		# 音符事件：以 tick 为单位累加
		events,beat=[],0.0
		for n in tr.notes:
			if not n.is_rest and n.pitch>=0:
				on=int(round(beat*TPB))
				off=int(round((beat+n.duration)*TPB))
				events.append((on,'on',n.pitch))
				events.append((off,'off',n.pitch))
			beat+=n.duration
		events.sort(key=lambda e:(e[0],0 if e[1]=='off' else 1))

		last=0
		for tick,typ,pitch in events:
			delta=max(0,tick-last)
			last=tick
			if typ=='on':
				mt.append(mido.Message('note_on',note=pitch,velocity=100,time=delta,channel=0))
			else:
				mt.append(mido.Message('note_off',note=pitch,velocity=0,time=delta,channel=0))
		mt.append(mido.MetaMessage('end_of_track',time=0))
		mid.tracks.append(mt)
	return mid

def write_midi(mid:mido.MidiFile,path:str):
	if len(mid.tracks) <= 1:
		raise ValueError("没有可导出的音符")
	d=os.path.dirname(os.path.abspath(path))
	if d and not os.path.isdir(d):
		os.makedirs(d,exist_ok=True)
	mid.save(path)
	if not os.path.exists(path) or os.path.getsize(path)==0:
		raise IOError(f"写入失败或为空：{path}")

# ---------- MIDI 读（mido,tick 精确） ----------
def read_midi(path:str,fallback_bpm:int):
	"""返回 (bpm,[(name,program,text,[(pitch,start_beats,dur_beats),...]),...])"""
	mid=mido.MidiFile(path)
	tpb=mid.ticks_per_beat

	bpm=float(fallback_bpm)
	for tr in mid.tracks:
		for msg in tr:
			if msg.type=='set_tempo':
				bpm=mido.tempo2bpm(msg.tempo)
				break
		else:
			continue
		break
	if not (40 <= bpm <= 240):
		bpm=float(fallback_bpm)

	result=[]
	for tr in mid.tracks:
		if not any(m.type=='note_on' and m.velocity > 0 for m in tr):
			continue

		name,program,text="",0,""
		for msg in tr:
			if msg.type=='track_name' and not name:
				name=msg.name
			elif msg.type=='program_change':
				program=msg.program
			elif msg.type=='text' and not text:
				text=msg.text

		notes,active,tick=[],{},0
		for msg in tr:
			tick+=msg.time  # mido 迭代时 msg.time 是 delta tick
			if msg.type=='note_on' and msg.velocity > 0:
				active[msg.note]=tick
			elif msg.type=='note_off' or (msg.type=='note_on' and msg.velocity==0):
				if msg.note in active:
					s=active.pop(msg.note)
					notes.append((msg.note,s/tpb,(tick-s)/tpb))
		notes.sort(key=lambda x:x[1])
		result.append((name,program,text,notes))
	return bpm,result

# ---------- 反写：音符 → 简谱 ----------
def _build_pitch_map():
	rev={}
	for num,base in BASE_PITCH.items():
		for octave in range(-2,3):
			rev.setdefault(base+octave*12,(num,octave,0))
	for num,base in BASE_PITCH.items():
		for octave in range(-2,3):
			rev.setdefault(base+octave*12+1,(num,octave,1))
	for num,base in BASE_PITCH.items():
		for octave in range(-2,3):
			rev.setdefault(base+octave*12-1,(num,octave,-1))
	return rev

_PITCH_MAP=_build_pitch_map()

# 标准时值档位（降序），单位拍
_DUR_TABLE=[
	(4.0,"---"),(3.0,"--"),(2.0,"-"),(1.5,"="),(1.0,""),
	(0.75,"/="),(0.5,"/"),(0.375,"//="),(0.25,"//"),
	(0.1875,"///="),(0.125,"///"),(0.0625,"////"),
]

def _pitch_tok(pitch:int)->str:
	if pitch in _PITCH_MAP:
		num,octave,acc=_PITCH_MAP[pitch]
	else:
		nearest=min(_PITCH_MAP,key=lambda k:abs(k-pitch))
		num,octave,acc=_PITCH_MAP[nearest]
	tok=num
	if acc==1:
		tok+="#"
	elif acc==-1:
		tok+="^"
	if octave > 0:
		tok+="'"*octave
	elif octave<0:
		tok+="."*(-octave)
	return tok

def _dur_split(dur:float):
	"""把时值拆成若干标准档位 (val,suffix)，用于单音符或休止的连音表示"""
	remaining=round(dur,4)
	parts=[]
	for val,s in _DUR_TABLE:
		while remaining>=val-1e-6:
			parts.append((val,s))
			remaining=round(remaining-val,4)
	if not parts:
		# 极小残余，保底
		parts.append((_DUR_TABLE[-1][0],_DUR_TABLE[-1][1]))
	return parts

def _emit_note(pitch:int,dur:float)->str:
	"""输出一个音符（或休止 0），若时值非标准则用 _ 连音拆分"""
	segs=_dur_split(dur)
	if pitch<0:
		return "".join("0"+s for _,s in segs)
	head=_pitch_tok(pitch)
	if len(segs)==1:
		return head+segs[0][1]
	return "_".join(head+s for _,s in segs)

def notes_to_jianpu(notes)->str:
	"""notes:[(pitch,start_beats,dur_beats),...]，返回紧凑无空格简谱"""
	parts,last=[],0.0
	for pitch,start,dur in notes:
		if start > last+1e-4:
			parts.append(_emit_note(-1,start-last))  # 休止用 pitch=-1
		parts.append(_emit_note(pitch,dur))
		last=max(last,start+dur)
	return "".join(parts)

def notes_match(parsed:List[NoteEvent],midi_notes,tol=0.05)->bool:
	"""只比音高序列+时值序列，避免起拍量化误差累积"""
	a=[(n.pitch,n.duration) for n in parsed if not n.is_rest]
	b=[(p,d) for p,s,d in midi_notes]
	if len(a)!=len(b):
		return False
	return all(p1==p2 and abs(d1-d2) <= tol for (p1,d1),(p2,d2) in zip(a,b))

# ---------- 播放器 ----------
class MidiPlayer:
	def __init__(self,on_state):
		self.on_state=on_state
		self.state='stopped'
		self._stop_event=threading.Event()

	def _set(self,s):
		self.state=s
		self.on_state(s)

	def play(self,path,error_cb=None):
		if self.state in ('playing','paused'):
			return
		if not os.path.exists(path) or os.path.getsize(path)==0:
			error_cb and error_cb(f"文件不存在或为空：{path}")
			return
		self._stop_event.clear()
		self._set('playing')

		def run():
			try:
				import pygame
				if not pygame.mixer.get_init():
					pygame.mixer.init()
				pygame.mixer.music.load(path)
				pygame.mixer.music.play()
				while not self._stop_event.is_set():
					if self.state=='playing' and not pygame.mixer.music.get_busy():
						break
					time.sleep(0.1)
				pygame.mixer.music.stop()
				self._set('stopped')
			except Exception as e:
				self._set('stopped')
				try:
					sysname=platform.system()
					if sysname=="Windows":
						os.startfile(path)
					elif sysname=="Darwin":
						subprocess.run(["open",path],check=True)
					else:
						subprocess.run(["xdg-open",path],check=True)
				except Exception as e2:
					error_cb and error_cb(f"播放失败：{e}\n系统播放器也失败：{e2}")

		threading.Thread(target=run,daemon=True).start()

	def pause(self):
		if self.state=='playing':
			import pygame
			if pygame.mixer.get_init():
				pygame.mixer.music.pause()
			self._set('paused')

	def resume(self):
		if self.state=='paused':
			import pygame
			if pygame.mixer.get_init():
				pygame.mixer.music.unpause()
			self._set('playing')

	def stop(self):
		if self.state=='stopped':
			return
		self._stop_event.set()
		try:
			import pygame
			if pygame.mixer.get_init():
				pygame.mixer.music.stop()
		except Exception:
			pass
		self._set('stopped')

# ---------- 编辑器 ----------
class Editor:
	def __init__(self,root):
		self.root=root
		self.root.title(APP_TITLE)
		self.root.geometry("960x680")

		self.tracks:List[Track]=[]
		self.current_index=-1
		self._suppress=False
		self._track_counter=0
		self.current_file:Optional[str]=None
		self._dirty=False
		self.player=MidiPlayer(lambda s:root.after(0,self._apply_player_state,s))

		self._build_menu()
		self._build_ui()
		self._update_title()
		self._add_track(None)

	# ---------- 菜单 ----------
	def _build_menu(self):
		menubar=tk.Menu(self.root)
		fm=tk.Menu(menubar,tearoff=0)
		fm.add_command(label="新建",accelerator="Ctrl+N",command=self.new_file)
		fm.add_command(label="打开 MIDI...",accelerator="Ctrl+O",command=self.open_file)
		fm.add_command(label="保存 MIDI",accelerator="Ctrl+S",command=self.save_file)
		fm.add_command(label="另存为 MIDI...",accelerator="Ctrl+Shift+S",command=self.save_file_as)
		fm.add_separator()
		fm.add_command(label="退出",command=self.on_close)
		menubar.add_cascade(label="文件",menu=fm)

		hm=tk.Menu(menubar,tearoff=0)
		hm.add_command(label="帮助/语法说明",command=self.show_help)
		hm.add_command(label="关于",command=self.show_about)
		menubar.add_cascade(label="帮助",menu=hm)
		self.root.config(menu=menubar)

		self.root.bind("<Control-n>",lambda e:self.new_file())
		self.root.bind("<Control-o>",lambda e:self.open_file())
		self.root.bind("<Control-s>",lambda e:self.save_file())
		self.root.bind("<Control-Shift-S>",lambda e:self.save_file_as())
		self.root.protocol("WM_DELETE_WINDOW",self.on_close)

	# ---------- UI ----------
	def _build_ui(self):
		top=ttk.Frame(self.root,padding=6)
		top.pack(fill=tk.X)

		ttk.Label(top,text="BPM:").pack(side=tk.LEFT)
		self.bpm_var=tk.IntVar(value=120)
		self.bpm_spin=ttk.Spinbox(top,from_=40,to=240,width=5,
									textvariable=self.bpm_var,command=self._on_bpm_change)
		self.bpm_spin.pack(side=tk.LEFT,padx=(0,12))
		self.bpm_spin.bind("<Return>",self._on_bpm_enter)
		self.bpm_spin.bind("<FocusOut>",lambda e:self._on_bpm_change())

		self.btn_play=ttk.Button(top,text="▶ 播放",command=self.toggle_play)
		self.btn_play.pack(side=tk.LEFT,padx=2)
		self.btn_pause=ttk.Button(top,text="⏸ 暂停",command=self.toggle_pause,state=tk.DISABLED)
		self.btn_pause.pack(side=tk.LEFT,padx=2)
		self.btn_stop=ttk.Button(top,text="⏹ 停止",command=self.player.stop,state=tk.DISABLED)
		self.btn_stop.pack(side=tk.LEFT,padx=2)
		ttk.Button(top,text="＋ 添加音轨",command=self.add_track_dialog).pack(side=tk.LEFT,padx=(12,2))

		body=ttk.PanedWindow(self.root,orient=tk.HORIZONTAL)
		body.pack(fill=tk.BOTH,expand=True,padx=6,pady=6)

		left=ttk.Frame(body)
		body.add(left,weight=1)
		ttk.Label(left,text="音轨列表").pack(anchor=tk.W)
		self.track_listbox=tk.Listbox(left,exportselection=False)
		self.track_listbox.pack(fill=tk.BOTH,expand=True)
		self.track_listbox.bind("<<ListboxSelect>>",self._on_select_track)

		btns=ttk.Frame(left)
		btns.pack(fill=tk.X,pady=4)
		ttk.Button(btns,text="删除",command=self.delete_track).pack(side=tk.LEFT,expand=True,fill=tk.X,padx=2)
		ttk.Button(btns,text="清空",command=self.clear_track).pack(side=tk.LEFT,expand=True,fill=tk.X,padx=2)

		right=ttk.Frame(body)
		body.add(right,weight=4)
		info=ttk.Frame(right)
		info.pack(fill=tk.X)

		ttk.Label(info,text="音轨名(仅ASCII):").pack(side=tk.LEFT)
		self.name_var=tk.StringVar()
		self.name_entry=ttk.Entry(info,textvariable=self.name_var,width=15)
		self.name_entry.pack(side=tk.LEFT,padx=4)
		self.name_entry.bind("<Return>",self._on_name_enter)
		self.name_entry.bind("<FocusOut>",lambda e:self._save_current_text())
		self.name_var.trace_add("write",self._on_name_changed)

		ttk.Label(info,text="音色(0-127):").pack(side=tk.LEFT,padx=(12,0))
		self.prog_var=tk.IntVar(value=0)
		prog=ttk.Spinbox(info,from_=0,to=127,width=5,textvariable=self.prog_var,command=self._save_current_text)
		prog.pack(side=tk.LEFT)
		prog.bind("<Return>",lambda e:self._save_current_text())
		prog.bind("<FocusOut>",lambda e:self._save_current_text())

		ttk.Label(right,text="简谱内容（仅ASCII，可多行）：").pack(anchor=tk.W,pady=(8,2))
		self.text=tk.Text(right,font=("Consolas",14),wrap=tk.WORD)
		self.text.pack(fill=tk.BOTH,expand=True)
		self.text.bind("<<Modified>>",self._on_text_modified)

		hint=("语法：1-7 音名(0休止) | 1. 低音 1' 高音 | 1/ 八分 1// 十六分 1/// 三十二分 1//// 六十四分 | "
				"1= 附点 | 1- 二分 1--- 全音符 | 1# 升 1^ 降 | _ 连音")
		ttk.Label(self.root,text=hint,foreground="gray").pack(fill=tk.X,padx=6,pady=(0,4))

		self._status=ttk.Label(self.root,text="",foreground="red")
		self._status.pack(fill=tk.X,padx=6,pady=(0,2))

	# ---------- 状态 ----------
	def _update_title(self):
		name=os.path.basename(self.current_file) if self.current_file else "未命名.mid"
		self.root.title(f"{name}{'[*]' if self._dirty else ''}-{APP_TITLE}")

	def _mark_dirty(self):
		if not self._dirty:
			self._dirty=True
			self._update_title()

	def _flash(self,msg,ms=2000,ok=False):
		self._status.config(text=msg,foreground="green" if ok else "red")
		self.root.after(ms,lambda:self._status.config(text=""))

	def _on_text_modified(self,event=None):
		if self.text.edit_modified():
			# 过滤非 ASCII
			content=self.text.get("1.0",tk.END)
			if not is_ascii(content):
				cleaned=''.join(c for c in content if ord(c)<128)
				pos=self.text.index(tk.INSERT)
				self.text.delete("1.0",tk.END)
				self.text.insert("1.0",cleaned)
				try:
					self.text.mark_set(tk.INSERT,pos)
				except Exception:
					pass
				self._flash("简谱只能输入 ASCII 字符，已自动过滤")
			self._mark_dirty()
			self.text.edit_modified(False)

	def _apply_player_state(self,state):
		if state=='playing':
			self.btn_play.config(text="▶ 播放中",state=tk.DISABLED)
			self.btn_pause.config(text="⏸ 暂停",state=tk.NORMAL)
			self.btn_stop.config(state=tk.NORMAL)
		elif state=='paused':
			self.btn_play.config(text="▶ 播放中",state=tk.DISABLED)
			self.btn_pause.config(text="⏵ 继续",state=tk.NORMAL)
			self.btn_stop.config(state=tk.NORMAL)
		else:
			self.btn_play.config(text="▶ 播放",state=tk.NORMAL)
			self.btn_pause.config(text="⏸ 暂停",state=tk.DISABLED)
			self.btn_stop.config(state=tk.DISABLED)

	# ---------- BPM/音轨名 ----------
	def _on_bpm_change(self):
		try:
			v=max(40,min(240,int(self.bpm_var.get())))
		except Exception:
			v=120
		if v!=self.bpm_var.get():
			self.bpm_var.set(v)
		self._mark_dirty()

	def _on_bpm_enter(self,event=None):
		self._on_bpm_change()
		self.text.focus_set()
		return "break"

	def _on_name_changed(self,*args):
		val=self.name_var.get()
		if not is_ascii(val):
			self.name_var.set(''.join(c for c in val if ord(c)<128))
			self._flash("音轨名只能使用 ASCII 字符，已自动过滤")

	def _on_name_enter(self,event=None):
		self._save_current_text()
		self.text.focus_set()
		return "break"

	# ---------- 音轨管理 ----------
	def _next_name(self)->str:
		self._track_counter+=1
		return f"TRK {self._track_counter}"

	def _add_track(self,name,program=0,focus=True):
		name=ascii_name(name,self._next_name()) if name else self._next_name()
		self.tracks.append(Track(name=name,program=program))
		self._refresh_list()
		if focus:
			self._select_index(len(self.tracks)-1)
			self.name_entry.focus_set()
			self.name_entry.select_range(0,tk.END)

	def add_track_dialog(self):
		self._add_track(None)
		self._mark_dirty()

	def delete_track(self):
		if self.current_index<0:
			return
		del self.tracks[self.current_index]
		self.current_index=-1
		self.text.delete("1.0",tk.END)
		self.name_var.set("")
		self.prog_var.set(0)
		self._refresh_list()
		if self.tracks:
			self._select_index(0)
		self._mark_dirty()

	def clear_track(self):
		self.text.delete("1.0",tk.END)
		self._mark_dirty()

	def _refresh_list(self):
		self._suppress=True
		self.track_listbox.delete(0,tk.END)
		for i,tr in enumerate(self.tracks):
			self.track_listbox.insert(tk.END,f"{i+1}. {tr.name} (prog {tr.program})")
		self._suppress=False
		if self.tracks and self.current_index<0:
			self._select_index(0)

	def _select_index(self,idx):
		if not (0 <= idx<len(self.tracks)):
			return
		self._suppress=True
		self.track_listbox.selection_clear(0,tk.END)
		self.track_listbox.selection_set(idx)
		self._suppress=False
		self._load_track(idx)

	def _load_track(self,idx):
		self.current_index=idx
		tr=self.tracks[idx]
		self.name_var.set(tr.name)
		self.prog_var.set(tr.program)
		self.text.delete("1.0",tk.END)
		self.text.insert("1.0",tr.text)
		self.text.edit_modified(False)

	def _on_select_track(self,event=None):
		if self._suppress:
			return
		sel=self.track_listbox.curselection()
		if not sel or sel[0]==self.current_index:
			return
		self._save_current_text()
		self._load_track(sel[0])

	def _save_current_text(self):
		if not (0 <= self.current_index<len(self.tracks)):
			return
		tr=self.tracks[self.current_index]
		new_name=ascii_name(self.name_var.get(),tr.name)
		try:
			new_prog=max(0,min(127,int(self.prog_var.get())))
		except Exception:
			new_prog=tr.program
		new_text=self.text.get("1.0",tk.END).strip()
		if not is_ascii(new_text):
			new_text=''.join(c for c in new_text if ord(c)<128)
		if (tr.name,tr.program,tr.text)!=(new_name,new_prog,new_text):
			tr.name,tr.program,tr.text=new_name,new_prog,new_text
			self._mark_dirty()
			self._suppress=True
			self.track_listbox.delete(self.current_index)
			self.track_listbox.insert(self.current_index,f"{self.current_index+1}. {tr.name} (prog {tr.program})")
			self.track_listbox.selection_clear(0,tk.END)
			self.track_listbox.selection_set(self.current_index)
			self._suppress=False

	def _collect(self)->List[Track]:
		self._save_current_text()
		return [parse_track(tr.text,tr.name,tr.program) for tr in self.tracks]

	# ---------- 播放 ----------
	def toggle_play(self):
		if self.player.state in ('playing','paused'):
			return
		try:
			tracks=self._collect()
			if not any(tr.notes for tr in tracks):
				self._flash("没有可播放的音符")
				return
			mid=build_mido(tracks,self.bpm_var.get())
			if len(mid.tracks)<=1:
				self._flash("没有可播放的音符")
				return
			path=os.path.join(tempfile.gettempdir(),"_jianpu_play.mid")
			write_midi(mid,path)
			self.player.play(path,error_cb=lambda m:self.root.after(0,lambda:self._flash(m,5000)))
		except Exception as e:
			self._flash(f"播放失败：{e}",5000)

	def toggle_pause(self):
		if self.player.state=='playing':
			self.player.pause()
		elif self.player.state=='paused':
			self.player.resume()

	# ---------- 文件 ----------
	def new_file(self):
		self.player.stop()
		self.tracks.clear()
		self.current_index=-1
		self._track_counter=0
		self.current_file=None
		self._dirty=False
		self.text.delete("1.0",tk.END)
		self.name_var.set("")
		self.prog_var.set(0)
		self._add_track(None,focus=False)
		self._update_title()

	def open_file(self):
		path=filedialog.askopenfilename(title="打开 MIDI",filetypes=[("MIDI 文件","*.mid *.midi")])
		if not path:
			return
		try:
			bpm,infos=read_midi(path,self.bpm_var.get())
		except Exception as e:
			self._flash(f"打开失败：{e}",5000)
			return

		self.bpm_var.set(int(round(bpm)))
		self.player.stop()
		self.tracks.clear()
		self.current_index=-1
		self._track_counter=0
		for name,program,file_text,notes in infos:
			safe=ascii_name(name,self._next_name())
			jianpu=""
			if file_text:
				parsed=parse_track(file_text,safe,program)
				if notes_match(parsed.notes,notes):
					jianpu=file_text
			if not jianpu:
				jianpu=notes_to_jianpu(notes)
			self.tracks.append(Track(safe,program,jianpu))
		if not self.tracks:
			self._add_track(None,focus=False)
		self._refresh_list()
		self._select_index(0)
		self.current_file=path
		self._dirty=False
		self._update_title()
		self._flash(f"已打开 {os.path.basename(path)}（{len(self.tracks)} 轨）",ok=True)

	def save_file(self)->bool:
		if self.current_file is None:
			return self.save_file_as()
		try:
			mid=build_mido(self._collect(),self.bpm_var.get())
			write_midi(mid,self.current_file)
			self._dirty=False
			self._update_title()
			return True
		except Exception as e:
			self._flash(f"保存失败：{e}",5000)
			return False

	def save_file_as(self)->bool:
		path=filedialog.asksaveasfilename(title="另存为 MIDI",defaultextension=".mid",
											filetypes=[("MIDI 文件","*.mid")])
		if not path:
			return False
		self.current_file=path
		return self.save_file()

	def on_close(self):
		self.player.stop()
		self.root.destroy()

	# ---------- 帮助 ----------
	def show_help(self):
		text=(
			"MIDI 编辑器-HZY\n\n"
			"简谱语法（数字+升降+八度+时值）\n"
			"  1-7	音名（0 休止）\n"
			"  1# 1^  升/降\n"
			"  1. 1'  低/高八度（可叠加）\n"
			"  1/ 1// 1/// 1////   八分/十六分/三十二分/六十四分\n"
			"  1=     附点\n"
			"  1- 1---  二分/全音符\n"
			"  _      连音线\n\n"
			"示例：3/2//3//2/1//2//1/7.//1//7./6.//7.//6.---\n\n"
			"文件（仅 MIDI）\n"
			"  Ctrl+N 新建/Ctrl+O 打开/Ctrl+S 保存/Ctrl+Shift+S 另存为\n"
			"  未保存时标题显示 文件名[*]，保存成功后 [*] 消失\n"
			"  保存时简谱原文写入该轨 text 元事件；打开时匹配则用原文，否则反写\n\n"
			"播放：▶ 播放/⏸ 暂停/⏹ 停止\n"
			"简谱框只能输入 ASCII；音轨名只支持 ASCII，默认 TRK 1、TRK 2 ...\n"
		)
		win=tk.Toplevel(self.root)
		win.title("帮助/语法说明")
		win.geometry("600x580")
		t=tk.Text(win,font=("Consolas",11),wrap=tk.WORD)
		t.pack(fill=tk.BOTH,expand=True)
		t.insert("1.0",text)
		t.config(state=tk.DISABLED)
		ttk.Button(win,text="关闭",command=win.destroy).pack(pady=6)

	def show_about(self):
		messagebox.showinfo("关于",f"{APP_TITLE}\n\n简谱 ⇄ MIDI 编辑器，基于 mido（tick 精确计时）。")

def main():
	root=tk.Tk()
	Editor(root)
	root.mainloop()

if __name__=="__main__":
	main()