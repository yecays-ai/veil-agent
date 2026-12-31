Option Explicit
Dim shell, files, root, packaged, electron, command, shortcut, link
Set shell = CreateObject("WScript.Shell")
Set files = CreateObject("Scripting.FileSystemObject")
root = files.GetParentFolderName(WScript.ScriptFullName)
packaged = files.BuildPath(root, "desktop\dist\VEIL-win32-x64\VEIL.exe")
electron = files.BuildPath(root, "desktop\node_modules\electron\dist\electron.exe")
shell.CurrentDirectory = files.BuildPath(root, "desktop")
If files.FileExists(packaged) Then
  ' Starting the EXE directly bypasses the user's shortcut launch settings.
  shortcut = files.BuildPath(shell.SpecialFolders("Desktop"), "VEIL.lnk")
  If files.FileExists(shortcut) Then
    Set link = shell.CreateShortcut(shortcut)
    If StrComp(link.TargetPath, packaged, vbTextCompare) = 0 And link.Arguments = "" Then
      If MsgBox("Open VEIL using your desktop shortcut and its existing permissions?" & vbCrLf & shortcut, vbOKCancel + vbQuestion, "VEIL") <> vbOK Then WScript.Quit 1
      shell.Run Chr(34) & shortcut & Chr(34), 1, False
      WScript.Quit 0
    End If
  End If
  command = Chr(34) & packaged & Chr(34)
ElseIf files.FileExists(electron) Then
  If Not files.FileExists(files.BuildPath(root, "desktop\bookkeeping\dist\index.html")) Then
    MsgBox "Please run setup-desktop.bat to build the bookkeeping app first.", 16, "VEIL"
    WScript.Quit 1
  End If
  command = Chr(34) & electron & Chr(34) & " ."
Else
  MsgBox "Please run setup-desktop.bat first.", 16, "VEIL"
  WScript.Quit 1
End If
shell.Run command, 0, False
