# Regenerate an animated terminal GIF with Charm VHS:
#   brew install vhs
#   vhs docs/tapes/doctor.tape
Output docs/media/doctor-demo.gif
Set FontSize 14
Set Width 960
Set Height 520
Set Framerate 15
Set Theme "GitHub Dark"

Type ".venv/bin/python3 scripts/doctor.py --live"
Enter
Sleep 6s
