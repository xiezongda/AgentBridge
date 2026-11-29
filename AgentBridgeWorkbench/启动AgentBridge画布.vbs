Option Explicit
Dim fso, shell, scriptDir, launcherPath, cmd
Set fso = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("WScript.Shell")
scriptDir = fso.GetParentFolderName(WScript.ScriptFullName)
launcherPath = fso.BuildPath(scriptDir, "launch_workbench_app.py")
cmd = "pythonw.exe -B """ & launcherPath & """"
shell.CurrentDirectory = scriptDir
shell.Run cmd, 0, False
