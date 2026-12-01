# Runs exporter/TbTool.java against the running ETK Transbase server.
#   tools\tbtool.ps1 query "SELECT ..."      tools\tbtool.ps1 --max 10 query "..."
$root = Resolve-Path (Join-Path $PSScriptRoot '..')
$e = Join-Path $root 'BMWgroup\ETKLokal\javaclient'
$cp = "$e\libs\tbjdbc.jar;$e\tomcat\webapps\javaserver\WEB-INF\classes"
& java "-Dfile.encoding=UTF-8" "-Dstdout.encoding=UTF-8" -cp $cp (Join-Path $root 'exporter\TbTool.java') @args
