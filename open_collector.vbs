Option Explicit
Dim shell, fso, base, pyw
Set shell = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
base = fso.GetParentFolderName(WScript.ScriptFullName)
pyw = base & "\.venv\Scripts\pythonw.exe"
If Not fso.FileExists(pyw) Then
    MsgBox "Program is not installed yet. Run install_windows.bat first.", 16, "Avito Collector"
    WScript.Quit 1
End If
shell.CurrentDirectory = base
shell.Run Chr(34) & pyw & Chr(34) & " -m avito_collector.gui", 0, False
