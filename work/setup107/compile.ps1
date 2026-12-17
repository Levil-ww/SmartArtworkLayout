$root=(Resolve-Path 'runtime/AutoLayoutTool').Path
Get-ChildItem $root -Recurse | Sort-Object FullName -Descending | ForEach-Object {
$cmd=if($_.PSIsContainer){'RMDir'}else{'Delete'}
$cmd+' "$INSTDIR'+$_.FullName.Substring($root.Length)+'"'
} | Set-Content files.nsh -Encoding utf8BOM
& ./node_modules/@nsis-u/makensis/makensis.exe /V2 setup.nsi
