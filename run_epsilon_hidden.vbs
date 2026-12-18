' Starts Epsilon in standby with no visible console window (used by the Startup shortcut).
Set fso = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("WScript.Shell")
root = fso.GetParentFolderName(WScript.ScriptFullName)
shell.CurrentDirectory = root
shell.Run """" & root & "\.venv\Scripts\python.exe"" main.py", 0, False
