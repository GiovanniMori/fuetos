Option Explicit
Dim shell, files, base, uv, command
Set shell = CreateObject("WScript.Shell")
Set files = CreateObject("Scripting.FileSystemObject")
base = files.GetParentFolderName(WScript.ScriptFullName)
uv = shell.ExpandEnvironmentStrings("%USERPROFILE%") & "\.local\bin\uv.exe"
If Not files.FileExists(uv) Then
  MsgBox "O uv nao foi encontrado em " & uv, 16, "Fuetos"
  WScript.Quit 1
End If
shell.CurrentDirectory = base
command = Chr(34) & uv & Chr(34) & " run --no-project --python 3.12 " & Chr(34) & base & "\fitas_gui.py" & Chr(34)
shell.Run command, 0, False
