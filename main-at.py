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
import bisect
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
TPB=480
BEAT_W=40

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

# ---------- MIDI 写 ----------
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

# ---------- MIDI 读 ----------
def read_midi(path:str,fallback_bpm:int):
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
			tick+=msg.time
			if msg.type=='note_on' and msg.velocity > 0:
				active[msg.note]=tick
			elif msg.type=='note_off' or (msg.type=='note_on' and msg.velocity==0):
				if msg.note in active:
					s=active.pop(msg.note)
					notes.append((msg.note,s/tpb,(tick-s)/tpb))
		notes.sort(key=lambda x:x[1])
		result.append((name,program,text,notes))
	return bpm,result

# ---------- 反写 ----------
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
	remaining=round(dur,4)
	parts=[]
	for val,s in _DUR_TABLE:
		while remaining>=val-1e-6:
			parts.append((val,s))
			remaining=round(remaining-val,4)
	if not parts:
		parts.append((_DUR_TABLE[-1][0],_DUR_TABLE[-1][1]))
	return parts

def _emit_note(pitch:int,dur:float)->str:
	segs=_dur_split(dur)
	if pitch<0:
		return "".join("0"+s for _,s in segs)
	head=_pitch_tok(pitch)
	if len(segs)==1:
		return head+segs[0][1]
	return "_".join(head+s for _,s in segs)

def notes_to_jianpu(notes)->str:
	parts,last=[],0.0
	for pitch,start,dur in notes:
		if start > last+1e-4:
			parts.append(_emit_note(-1,start-last))
		parts.append(_emit_note(pitch,dur))
		last=max(last,start+dur)
	return "".join(parts)

def notes_match(parsed:List[NoteEvent],midi_notes,tol=0.05)->bool:
	a=[(n.pitch,n.duration) for n in parsed if not n.is_rest]
	b=[(p,d) for p,s,d in midi_notes]
	if len(a)!=len(b):
		return False
	return all(p1==p2 and abs(d1-d2) <= tol for (p1,d1),(p2,d2) in zip(a,b))

# ---------- 播放窗口（调度器） ----------
class PlayWindow:
	def __init__(self,parent,editor,midi_path):
		self.editor=editor
		self.midi_path=midi_path
		self.win=tk.Toplevel(parent)
		self.win.title("播放视图")
		self.win.geometry("900x420")
		self.win.protocol("WM_DELETE_WINDOW",self.close)
		self.beat_w=BEAT_W
		self.margin_l=70
		self.margin_r=20
		self.playing=False
		self.paused=False
		self.start_beat=0.0
		self.total_beats=1.0
		self._drag=False
		self._hover_set=set()
		self._rects=[]
		self._notes=[]
		self._note_items={}
		self._content_w=0
		self._H=200
		self._manual_until=0.0
		self._last_follow=0.0
		self._tick_id=None

		self._stop_flag=threading.Event()
		self._events=[]
		self._event_times=[]
		self._total_sec=0.0
		self._end_sec=0.0
		self._current_sec=0.0
		self._next_idx=0
		self._midi_out=None
		self._out_ready=False
		self._base_mono=time.monotonic()
		self._base_sec=0.0

		top=ttk.Frame(self.win,padding=4)
		top.pack(fill=tk.X)
		self.lbl=ttk.Label(top,text="")
		self.lbl.pack(side=tk.LEFT)
		ttk.Button(top,text="⏸ 暂停/继续",command=self.toggle_pause).pack(side=tk.RIGHT,padx=2)
		ttk.Button(top,text="⏹ 停止",command=self.stop).pack(side=tk.RIGHT,padx=2)

		wrap=ttk.Frame(self.win)
		wrap.pack(fill=tk.BOTH,expand=True)
		self.canvas=tk.Canvas(wrap,bg="#1e1e1e",highlightthickness=0)
		hs=ttk.Scrollbar(wrap,orient=tk.HORIZONTAL,command=self.canvas.xview)
		self.canvas.config(xscrollcommand=hs.set)
		hs.pack(side=tk.BOTTOM,fill=tk.X)
		self.canvas.pack(side=tk.TOP,fill=tk.BOTH,expand=True)
		self.canvas.bind("<ButtonPress-1>",self._on_press)
		self.canvas.bind("<B1-Motion>",self._on_drag)
		self.canvas.bind("<ButtonRelease-1>",self._on_release)
		self.canvas.bind("<Motion>",self._on_motion)
		self.canvas.bind("<MouseWheel>",self._on_wheel)

		self._load_events()
		self._draw()
		self._start_scheduler()
		self._tick()
		self.seek_to_beat(0.0)
		self.playing=True

	def _load_events(self):
		try:
			mid=mido.MidiFile(self.midi_path)
			t=0.0
			events=[]
			for msg in mid:
				t+=msg.time
				if msg.is_meta:
					continue
				events.append((t,msg))
			self._events=events
			self._event_times=[x[0] for x in events]
			self._total_sec=t
		except Exception as e:
			self.editor._flash(f"读取播放事件失败：{e}",5000)

	def _start_scheduler(self):
		def loop():
			try:
				import pygame.midi
				pygame.midi.init()
				dev=pygame.midi.get_default_output_id()
				if dev<0:
					dev=0
				self._midi_out=pygame.midi.Output(dev)
				self._out_ready=True
			except Exception as e:
				self.editor.root.after(0,lambda:self.editor._flash(f"MIDI 输出失败：{e}",5000))
				self._out_ready=False

			while not self._stop_flag.is_set():
				if self.playing and not self.paused:
					self._current_sec=self._base_sec+(time.monotonic()-self._base_mono)
					if self._out_ready:
						while self._next_idx < len(self._events):
							abs_sec,msg=self._events[self._next_idx]
							if abs_sec<=self._current_sec:
								try:
									self._send(msg)
								except Exception:
									pass
								self._next_idx+=1
							else:
								break
					if self._current_sec>self._end_sec+0.05:
						self.playing=False
				time.sleep(0.005)

			try:
				if self._midi_out is not None:
					self._midi_out.close()
			except Exception:
				pass
			try:
				import pygame.midi
				pygame.midi.quit()
			except Exception:
				pass

		threading.Thread(target=loop,daemon=True).start()

	def _send(self,msg):
		if msg.type=='note_on':
			self._midi_out.note_on(msg.note,msg.velocity,msg.channel)
		elif msg.type=='note_off':
			self._midi_out.note_off(msg.note,msg.velocity,msg.channel)
		elif msg.type=='program_change':
			self._midi_out.set_instrument(msg.program,msg.channel)
		elif msg.type=='control_change':
			self._midi_out.write_short(0xB0+msg.channel,msg.control,msg.value)

	def _all_notes_off(self):
		if not self._out_ready or self._midi_out is None:
			return
		for ch in range(16):
			try:
				self._midi_out.write_short(0xB0+ch,123,0)
			except Exception:
				pass

	def seek_to_beat(self,beat):
		spb=60.0/max(40,min(240,self.editor.bpm_var.get()))
		target=beat*spb
		self._all_notes_off()
		self._base_sec=target
		self._base_mono=time.monotonic()
		self._current_sec=target
		self.start_beat=beat
		self._next_idx=bisect.bisect_left(self._event_times,target) if self._event_times else 0
		self._manual_until=0.0
		self._last_follow=0.0

	def _draw(self):
		c=self.canvas
		if not c.winfo_exists():
			return
		c.delete("all")
		self._rects=[]
		self._notes=[]
		self._note_items={}
		tracks=self.editor.tracks
		n=max(len(tracks),1)
		H=max(c.winfo_height(),200)
		row_h=max(36,H//n)
		spb=60.0/max(40,min(240,self.editor.bpm_var.get()))
		track_notes=[]
		max_beats=1.0
		for tr in tracks:
			notes=parse_track(tr.text,tr.name,tr.program).notes
			track_notes.append(notes)
			total=sum(x.duration for x in notes) or 1.0
			max_beats=max(max_beats,total)
		self.total_beats=max_beats
		self._end_sec=max_beats*spb
		content_w=self.margin_l+max_beats*self.beat_w+self.margin_r+100
		self._content_w=content_w
		self._H=H
		max_x=content_w

		for ti,(tr,notes) in enumerate(zip(tracks,track_notes)):
			y0=ti*row_h
			y_mid=y0+row_h/2
			c.create_text(6,y_mid,anchor="w",fill="#9ad",font=("Consolas",9),text=tr.name[:10])
			c.create_line(self.margin_l,y_mid,content_w-self.margin_r,y_mid,fill="#333")
			x=self.margin_l
			cur_beat=0.0
			for ni,n2 in enumerate(notes):
				w=max(n2.duration*self.beat_w,1)
				s_b=cur_beat
				e_b=cur_beat+n2.duration
				ids=[]
				if n2.is_rest:
					rid=c.create_rectangle(x,y_mid-5,x+w-1,y_mid+5,fill="#555",outline="#222")
					ids.append((rid,"#555"))
				else:
					p=max(36,min(96,n2.pitch))
					ratio=(96-p)/(96-36)
					y_note=y0+6+ratio*(row_h-12)
					r=4
					cx=x+(w-1)/2
					rid=c.create_rectangle(cx-r,y_note-r,cx+r,y_note+r,fill="#4a9eff",outline="#ddd")
					ids.append((rid,"#4a9eff"))
					tok=Editor._note_raw(n2)
					tid=c.create_text(cx,y_note-r-7,text=tok,fill="#ccc",font=("Consolas",8),anchor="center")
					ids.append((tid,"#ccc"))
				self._note_items[(ti,ni)]=ids
				self._rects.append((x,y0,x+w-1,y0+row_h-1,ti,ni))
				self._notes.append((ti,ni,s_b,e_b))
				cur_beat=e_b
				x+=w
			max_x=max(max_x,x+self.margin_r)
			c.create_line(0,y0+row_h,content_w,y0+row_h,fill="#2a2a2a")

		if max_x>content_w:
			content_w=max_x
			self._content_w=content_w

		self.scan=c.create_line(self.margin_l,0,self.margin_l,H,fill="#ff5252",width=2)
		c.config(scrollregion=(0,0,content_w,H))
		try:
			c.xview_moveto(0)
		except Exception:
			pass
		self._place_scan(self._current_sec/spb)
		self._apply_hover()

	def _apply_hover(self):
		for key,ids in self._note_items.items():
			on=key in self._hover_set
			for iid,base in ids:
				try:
					self.canvas.itemconfig(iid,fill=("#ffd54f" if on else base))
				except Exception:
					pass

	def _place_scan(self,beat):
		x=self.margin_l+beat*self.beat_w
		try:
			self.canvas.coords(self.scan,x,0,x,self._H)
		except Exception:
			pass

	def _tick(self):
		if not self.win.winfo_exists():
			return
		try:
			if self.playing and not self.paused:
				sec=self._current_sec
				spb=60.0/max(40,min(240,self.editor.bpm_var.get()))
				beat=sec/spb
				if sec>=self._end_sec+0.05:
					self.stop()
					return
				self._place_scan(beat)
				self.lbl.config(text=f"{beat:.2f} / {self.total_beats:.2f} 拍")
				now=time.time()
				if now>=self._manual_until and now-self._last_follow>=0.3:
					x=self.margin_l+beat*self.beat_w
					v0,v1=self.canvas.xview()
					total=self._content_w or 1
					left=v0*total
					right=v1*total
					view_w=right-left
					edge=view_w*0.15
					if view_w>0 and (x>right-edge or x<left+edge):
						target=max(0,min(total-view_w,x-view_w*0.5))
						self.canvas.xview_moveto(target/total)
						self._last_follow=now
		finally:
			if self.win.winfo_exists():
				self._tick_id=self.win.after(50,self._tick)

	def toggle_pause(self):
		if not self.playing:
			return
		self.paused=not self.paused
		if self.paused:
			self._all_notes_off()
		else:
			self._base_sec=self._current_sec
			self._base_mono=time.monotonic()

	def stop(self):
		self.close()

	def close(self):
		self.playing=False
		self.paused=False
		self._stop_flag.set()
		if self._tick_id is not None:
			try:
				self.win.after_cancel(self._tick_id)
			except Exception:
				pass
			self._tick_id=None
		try:
			self.win.destroy()
		except Exception:
			pass

	def _x_to_beat(self,x):
		real_x=self.canvas.canvasx(x)
		return max(0.0,min(self.total_beats,(real_x-self.margin_l)/self.beat_w))

	def _on_press(self,event):
		self._drag=True
		beat=self._x_to_beat(event.x)
		self._place_scan(beat)
		self.lbl.config(text=f"拖动到 拍 {beat:.2f}")

	def _on_drag(self,event):
		if not self._drag:
			return
		beat=self._x_to_beat(event.x)
		self._place_scan(beat)
		self.lbl.config(text=f"拖动到 拍 {beat:.2f}")

	def _on_release(self,event):
		if not self._drag:
			return
		self._drag=False
		beat=self._x_to_beat(event.x)
		self.seek_to_beat(beat)
		self.playing=True
		self.paused=False

	def _on_wheel(self,event):
		self.canvas.xview_scroll(-1 if event.delta>0 else 1,"units")
		self._manual_until=time.time()+1.5

	def _on_motion(self,event):
		cx=self.canvas.canvasx(event.x)
		cy=self.canvas.canvasy(event.y)
		key=None
		for (x1,y1,x2,y2,ti,ni) in self._rects:
			if x1 <= cx <= x2 and y1 <= cy <= y2:
				key=(ti,ni)
				break
		if key is None:
			new_set=set()
		else:
			target=None
			for (t2,n2,s,e) in self._notes:
				if t2==key[0] and n2==key[1]:
					target=(s,e)
					break
			if target is None:
				new_set=set()
			else:
				s,e=target
				new_set={(t2,n2) for (t2,n2,s2,e2) in self._notes
							if s2 < e-1e-6 and e2 > s+1e-6}
		if new_set!=self._hover_set:
			self._hover_set=new_set
			self._apply_hover()

# ---------- 编辑器 ----------
class Editor:
	def __init__(self,root):
		self.root=root
		self.root.title(APP_TITLE)
		self.root.geometry("1100x760")

		self.tracks:List[Track]=[]
		self.current_index=-1
		self._suppress=False
		self._track_counter=0
		self.current_file:Optional[str]=None
		self._dirty=False

		self._viz_hover=None
		self._hover_set=set()
		self._viz_rects=[]
		self._viz_notes=[]
		self._note_items={}
		self._content_w=0
		self._viz_drag_x=None
		self._viz_drag_view=(0.0,1.0)
		self._dragging_viz=False
		self.play_win=None

		self._build_menu()
		self._build_ui()
		self._update_title()
		self._add_track(None)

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

		ttk.Button(top,text="▶ 播放",command=self.toggle_play).pack(side=tk.LEFT,padx=2)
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

		vpane=ttk.PanedWindow(right,orient=tk.VERTICAL)
		vpane.pack(fill=tk.BOTH,expand=True,pady=(6,0))

		edit_frame=ttk.Frame(vpane)
		vpane.add(edit_frame,weight=2)
		ttk.Label(edit_frame,text="简谱内容（仅ASCII，可多行）：").pack(anchor=tk.W)
		self.text=tk.Text(edit_frame,font=("Consolas",14),wrap=tk.WORD)
		self.text.pack(fill=tk.BOTH,expand=True)
		self.text.bind("<<Modified>>",self._on_text_modified)

		viz_frame=ttk.Frame(vpane)
		vpane.add(viz_frame,weight=3)
		ttk.Label(viz_frame,text="可视化预览（拖动/滚轮横向滑动，悬停高亮同时发声音符）：").pack(anchor=tk.W)
		viz_wrap=ttk.Frame(viz_frame)
		viz_wrap.pack(fill=tk.BOTH,expand=True)
		self.viz=tk.Canvas(viz_wrap,bg="#1e1e1e",highlightthickness=0,height=260)
		hscroll=ttk.Scrollbar(viz_wrap,orient=tk.HORIZONTAL,command=self.viz.xview)
		self.viz.config(xscrollcommand=hscroll.set)
		hscroll.pack(side=tk.BOTTOM,fill=tk.X)
		self.viz.pack(side=tk.TOP,fill=tk.BOTH,expand=True)
		self.viz.bind("<Motion>",self._on_viz_motion)
		self.viz.bind("<Leave>",lambda e:self._set_viz_hover(None))
		self.viz.bind("<ButtonPress-1>",self._viz_drag_start)
		self.viz.bind("<B1-Motion>",self._viz_drag_move)
		self.viz.bind("<ButtonRelease-1>",self._viz_drag_end)
		self.viz.bind("<MouseWheel>",lambda e:self._viz_wheel(e))

		hint=("语法：1-7 音名(0休止) | 1. 低音 1' 高音 | 1/ 八分 1// 十六分 1/// 三十二分 1//// 六十四分 | "
				"1= 附点 | 1- 二分 1--- 全音符 | 1# 升 1^ 降 | _ 连音")
		ttk.Label(self.root,text=hint,foreground="gray").pack(fill=tk.X,padx=6,pady=(0,4))

		self._status=ttk.Label(self.root,text="",foreground="red")
		self._status.pack(fill=tk.X,padx=6,pady=(0,2))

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
			self._redraw_viz()

	def _on_bpm_change(self):
		try:
			v=max(40,min(240,int(self.bpm_var.get())))
		except Exception:
			v=120
		if v!=self.bpm_var.get():
			self.bpm_var.set(v)
		self._mark_dirty()
		self._redraw_viz()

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
		self._redraw_viz()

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
		self._redraw_viz()

	def clear_track(self):
		self.text.delete("1.0",tk.END)
		self._mark_dirty()
		self._redraw_viz()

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
		self._redraw_viz()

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
			self._redraw_viz()

	def _collect(self)->List[Track]:
		self._save_current_text()
		return [parse_track(tr.text,tr.name,tr.program) for tr in self.tracks]

	def toggle_play(self):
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
			if self.play_win is not None and self.play_win.win.winfo_exists():
				try:
					self.play_win.close()
				except Exception:
					pass
			self.play_win=PlayWindow(self.root,self,path)
		except Exception as e:
			self._flash(f"播放失败：{e}",5000)

	def new_file(self):
		if self.play_win is not None and self.play_win.win.winfo_exists():
			self.play_win.close()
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
		self._redraw_viz()

	def open_file(self):
		path=filedialog.askopenfilename(title="打开 MIDI",filetypes=[("MIDI 文件","*.mid *.midi")])
		if not path:
			return
		try:
			bpm,infos=read_midi(path,self.bpm_var.get())
		except Exception as e:
			self._flash(f"打开失败：{e}",5000)
			return

		if self.play_win is not None and self.play_win.win.winfo_exists():
			self.play_win.close()
		self.bpm_var.set(int(round(bpm)))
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
		self._redraw_viz()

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
		if self.play_win is not None and self.play_win.win.winfo_exists():
			self.play_win.close()
		self.root.destroy()

	# ---------- 可视化 ----------
	def _set_viz_hover(self,key):
		if key==self._viz_hover:
			return
		self._viz_hover=key
		if key is None:
			self._hover_set=set()
		else:
			ti,ni=key
			target=None
			for (t2,n2,s,e) in self._viz_notes:
				if t2==ti and n2==ni:
					target=(s,e)
					break
			if target is None:
				self._hover_set=set()
			else:
				s,e=target
				self._hover_set={(t2,n2) for (t2,n2,s2,e2) in self._viz_notes
									if s2 < e-1e-6 and e2 > s+1e-6}
		self._apply_viz_hover()

	def _apply_viz_hover(self):
		for key,ids in self._note_items.items():
			on=key in self._hover_set
			for iid,base in ids:
				try:
					self.viz.itemconfig(iid,fill=("#ffd54f" if on else base))
				except Exception:
					pass

	def _on_viz_motion(self,event):
		if self._dragging_viz:
			return
		cx=self.viz.canvasx(event.x)
		cy=self.viz.canvasy(event.y)
		key=None
		for (x1,y1,x2,y2,ti,ni) in self._viz_rects:
			if x1 <= cx <= x2 and y1 <= cy <= y2:
				key=(ti,ni)
				break
		self._set_viz_hover(key)

	def _viz_drag_start(self,event):
		self._dragging_viz=True
		self._viz_drag_x=event.x
		self._viz_drag_view=self.viz.xview()

	def _viz_drag_move(self,event):
		if self._viz_drag_x is None:
			return
		dx=event.x-self._viz_drag_x
		w=self.viz.winfo_width() or 1
		v0,v1=self._viz_drag_view
		span=v1-v0
		if span<=0:
			return
		shift=-dx/w*span
		left=max(0,min(1-span,v0+shift))
		self.viz.xview_moveto(left)

	def _viz_drag_end(self,event):
		self._dragging_viz=False
		self._viz_drag_x=None
		self._on_viz_motion(event)

	def _viz_wheel(self,event):
		self.viz.xview_scroll(-1 if event.delta>0 else 1,"units")

	def _redraw_viz(self):
		c=self.viz
		if not c.winfo_exists():
			return
		c.delete("all")
		self._viz_rects=[]
		self._viz_notes=[]
		self._note_items={}
		H=max(c.winfo_height(),200)

		if not self.tracks:
			c.create_text(20,20,anchor="w",fill="#888",text="（无音轨）")
			self._content_w=0
			return

		n_tracks=len(self.tracks)
		row_h=max(40,H//max(n_tracks,1))
		margin_l=70
		margin_r=20

		track_notes=[]
		max_beats=1.0
		for tr in self.tracks:
			notes=parse_track(tr.text,tr.name,tr.program).notes
			track_notes.append(notes)
			total=sum(n.duration for n in notes) or 1.0
			max_beats=max(max_beats,total)

		beat_w=BEAT_W
		content_w=margin_l+max_beats*beat_w+margin_r+100
		self._content_w=content_w
		max_x=content_w

		for ti,(tr,notes) in enumerate(zip(self.tracks,track_notes)):
			y0=ti*row_h
			y_mid=y0+row_h/2

			c.create_text(6,y_mid,anchor="w",fill="#9ad",font=("Consolas",9),
							text=tr.name[:10])
			c.create_line(margin_l,y_mid,content_w-margin_r,y_mid,fill="#333")

			x=margin_l
			cur_beat=0.0
			for ni,n in enumerate(notes):
				w=max(n.duration*beat_w,1)
				s_b=cur_beat
				e_b=cur_beat+n.duration
				ids=[]
				if n.is_rest:
					rid=c.create_rectangle(x,y_mid-5,x+w-1,y_mid+5,fill="#555",outline="#222")
					ids.append((rid,"#555"))
				else:
					p=max(36,min(96,n.pitch))
					ratio=(96-p)/(96-36)
					y_note=y0+6+ratio*(row_h-12)
					r=4
					cx=x+(w-1)/2
					rid=c.create_rectangle(cx-r,y_note-r,cx+r,y_note+r,fill="#4a9eff",outline="#ddd")
					ids.append((rid,"#4a9eff"))
					tok=self._note_raw(n)
					tid=c.create_text(cx,y_note-r-7,text=tok,fill="#ccc",
										font=("Consolas",8),anchor="center")
					ids.append((tid,"#ccc"))
				self._note_items[(ti,ni)]=ids
				self._viz_rects.append((x,y0,x+w-1,y0+row_h-1,ti,ni))
				self._viz_notes.append((ti,ni,s_b,e_b))
				cur_beat=e_b
				x+=w
			max_x=max(max_x,x+margin_r)

			c.create_line(0,y0+row_h,content_w,y0+row_h,fill="#2a2a2a")

		if max_x>content_w:
			content_w=max_x
			self._content_w=content_w

		c.create_text(margin_l,H-6,anchor="w",fill="#888",font=("Consolas",9),
						text=f"共 {n_tracks} 轨  最长 {max_beats:g} 拍")
		c.config(scrollregion=(0,0,content_w,H))
		self._apply_viz_hover()

		if (self.play_win is not None and self.play_win.win.winfo_exists()
				and not self.play_win._drag
				and time.time()-self.play_win._manual_until>0):
			self.play_win._draw()

	@staticmethod
	def _note_raw(n):
		if n.is_rest:
			return "0"
		for p,(num,oct_,acc) in _PITCH_MAP.items():
			if p==n.pitch:
				tok=num
				if acc==1:
					tok+="#"
				elif acc==-1:
					tok+="^"
				if oct_ > 0:
					tok+="'"*oct_
				elif oct_ < 0:
					tok+="."*(-oct_)
				return tok
		return str(n.pitch)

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
			"播放：点 ▶ 播放 弹出播放视图，含暂停/继续、停止、拖动扫描线定位\n"
			"简谱框只能输入 ASCII；音轨名只支持 ASCII，默认 TRK 1、TRK 2 ...\n"
			"可视化：固定像素/拍，可拖动或滚轮横向滑动，悬停高亮同时发声音符\n"
		)
		win=tk.Toplevel(self.root)
		win.title("帮助/语法说明")
		win.geometry("600x620")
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