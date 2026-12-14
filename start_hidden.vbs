' Starts the bot with no window. Logs go to data\bot.log
Set fso = CreateObject("Scripting.FileSystemObject")
folder = fso.GetParentFolderName(WScript.ScriptFullName)
Set sh = CreateObject("WScript.Shell")
sh.CurrentDirectory = folder
sh.Run """" & folder & "\venv\Scripts\pythonw.exe"" """ & folder & "\bot.py""", 0, False
