param([int]$OwnerProcess, [string]$Selection)
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
Add-Type -AssemblyName UIAutomationClient,UIAutomationTypes
Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
using System.Text;
using System.Collections.Generic;
public static class ReleasePicker {
    [DllImport("user32.dll", CharSet=CharSet.Unicode)]
    public static extern IntPtr FindWindowEx(IntPtr parent, IntPtr previous, string cls, IntPtr title);
    [DllImport("user32.dll")] public static extern uint GetWindowThreadProcessId(IntPtr hwnd, out uint pid);
    [DllImport("user32.dll")] public static extern bool IsWindowVisible(IntPtr hwnd);
    [DllImport("user32.dll")] public static extern bool IsWindow(IntPtr hwnd);
    [DllImport("user32.dll")] public static extern IntPtr GetDlgItem(IntPtr hwnd, int id);
    [DllImport("user32.dll")] public static extern bool PostMessage(IntPtr hwnd, uint msg, IntPtr wp, IntPtr lp);
    private delegate bool EnumProc(IntPtr hwnd, IntPtr data);
    [DllImport("user32.dll")] private static extern bool EnumChildWindows(IntPtr hwnd, EnumProc cb, IntPtr data);
    [DllImport("user32.dll")] private static extern int GetDlgCtrlID(IntPtr hwnd);
    [DllImport("user32.dll", CharSet=CharSet.Unicode)] private static extern int GetClassName(IntPtr hwnd, StringBuilder buffer, int count);
    [DllImport("user32.dll", CharSet=CharSet.Unicode)] private static extern IntPtr SendMessage(IntPtr hwnd, uint msg, IntPtr wp, string value);
    public static string Controls(IntPtr dialog, string path) {
        IntPtr edit=IntPtr.Zero, ok=IntPtr.Zero;
        var controls=new List<string>();
        EnumChildWindows(dialog, delegate(IntPtr child, IntPtr unused) {
            var name=new StringBuilder(128);
            GetClassName(child,name,name.Capacity);
            int id=GetDlgCtrlID(child);
            string cls=name.ToString();
            if (IsWindowVisible(child)) {
                controls.Add(cls+"#"+id);
                if ((id==1001 || id==1148 || id==1152) && cls=="Edit") edit=child;
                if (id==1 && cls=="Button") ok=child;
            }
            return true;
        },IntPtr.Zero);
        if (edit!=IntPtr.Zero && ok!=IntPtr.Zero && SendMessage(edit,0x000C,IntPtr.Zero,path)!=IntPtr.Zero) {
            System.Threading.Thread.Sleep(250);
            PostMessage(ok,0x00F5,IntPtr.Zero,IntPtr.Zero);
            return "selected";
        }
        return String.Join(", ",controls.ToArray());
    }
}
'@
$scope = [Windows.Automation.TreeScope]
$ae = [Windows.Automation.AutomationElement]
$editType = [Windows.Automation.PropertyCondition]::new($ae::ControlTypeProperty,[Windows.Automation.ControlType]::Edit)
$okId = [Windows.Automation.PropertyCondition]::new($ae::AutomationIdProperty,'1')
$timer = [Diagnostics.Stopwatch]::StartNew()
do {
    $handle = [IntPtr]::Zero
    while (($handle = [ReleasePicker]::FindWindowEx([IntPtr]::Zero,$handle,'#32770',[IntPtr]::Zero)) -ne [IntPtr]::Zero) {
        $processNumber = [uint32]0
        [void][ReleasePicker]::GetWindowThreadProcessId($handle,[ref]$processNumber)
        if ($processNumber -eq $OwnerProcess -and [ReleasePicker]::IsWindowVisible($handle)) { break }
    }
    $dialog = if ($handle -ne [IntPtr]::Zero) { $ae::FromHandle($handle) }
    if ($dialog) {
        $children = [ReleasePicker]::Controls($handle,$Selection)
        if ($children -eq 'selected') {
            for ($attempt=0; $attempt -lt 35; $attempt++) {
                Start-Sleep -Milliseconds 100
                if (-not [ReleasePicker]::IsWindow($handle) -or -not [ReleasePicker]::IsWindowVisible($handle)) { exit 0 }
            }
            throw 'The native dialog accepted WM_SETTEXT but remained open after clicking its OK button.'
        }
        $edits = $dialog.FindAll($scope::Descendants,$editType)
        $edit = $edits | Where-Object { $_.Current.ClassName -eq 'Edit' -and ($_.Current.AutomationId -in '1001','1148' -or $_.Current.Name -match '文件|File name|Folder:') } | Select-Object -First 1
        $ok = $dialog.FindAll($scope::Descendants,$okId) | Where-Object { $_.Current.Name -match '打开|选择文件夹|Open|Select Folder' } | Select-Object -First 1
    }
    if ($edit -and $ok) { break }
    Start-Sleep -Milliseconds 100
} while ($timer.Elapsed.TotalSeconds -lt 25)
if (-not $edit -or -not $ok) {
    $details = if ($dialog) { @($edits | ForEach-Object { $_.Current.Name + '/' + $_.Current.AutomationId }) -join ', ' } else { 'no dialog handle' }
    if ($dialog) {
        $labels = $dialog.FindAll($scope::Descendants,[Windows.Automation.Condition]::TrueCondition) |
            Where-Object { $_.Current.ProcessId -eq $OwnerProcess -and $_.Current.ControlType.ProgrammaticName -in 'ControlType.Button','ControlType.ComboBox','ControlType.Edit' -and $_.Current.AutomationId -ne 'System.ItemNameDisplay' } |
            ForEach-Object { $_.Current.Name + '/' + $_.Current.ClassName + '/' + $_.Current.AutomationId }
        $details = $dialog.Current.Name + ' ' + ($labels -join ' | ') + ' HWND: ' + $children
    }
    throw "Picker unavailable for process $OwnerProcess ($details)"
}
$edit.GetCurrentPattern([Windows.Automation.ValuePattern]::Pattern).SetValue($Selection)
Start-Sleep -Milliseconds 150
if ($ok.GetSupportedPatterns() -contains [Windows.Automation.InvokePattern]::Pattern) {
    $ok.GetCurrentPattern([Windows.Automation.InvokePattern]::Pattern).Invoke()
} else {
    [void][ReleasePicker]::PostMessage($handle,0x0111,[IntPtr]1,[ReleasePicker]::GetDlgItem($handle,1))
}
