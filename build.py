# build.py
import PyInstaller.__main__
import os

PyInstaller.__main__.run([
    'main-at.py',
    '--onefile',
    '--windowed',
    '--name=MIDI-editor',
    '--icon=music.ico',
	'--hidden-import=mido',
	'--hidden-import=pygame',
	'--hidden-import=packaging',
	'--hidden-import=importlib_metadata',
])