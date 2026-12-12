using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Linq;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using SolidWorks.Interop.sldworks;

public partial class StaticRunner {
    // Simulation exposes the weld command through its native Connections menu.
    // The tree and PropertyManager are standard Win32 controls.
    static class WeldPropertyManager {
        const int SimulationTreeId=59904, StyleComboId=5762, WeldTitleId=99, AcceptId=4900, CancelId=4903;
        const uint TreeNext=0x110a, TreeGetItem=0x113e, TreeItemRect=0x1104, TreeEnsureVisible=0x1114;
        const uint ButtonClick=0x00f5, GetPopupMenu=0x01e1;

        [StructLayout(LayoutKind.Sequential)]
        struct Rect { public int left,top,right,bottom; }
        [StructLayout(LayoutKind.Sequential)]
        struct Point { public int x,y; }
        [StructLayout(LayoutKind.Sequential)]
        struct TreeItem {
            public uint mask;
            public IntPtr item;
            public uint state,stateMask;
            public IntPtr text;
            public int textCapacity,image,selectedImage,children;
            public IntPtr data;
        }
        delegate bool WindowCallback(IntPtr hwnd, IntPtr param);
        [DllImport("user32.dll")] static extern bool EnumWindows(WindowCallback visit, IntPtr param);
        [DllImport("user32.dll")] static extern bool EnumChildWindows(IntPtr root, WindowCallback visit, IntPtr param);
        [DllImport("user32.dll",CharSet=CharSet.Unicode)] static extern int GetClassName(IntPtr hwnd, StringBuilder name, int count);
        [DllImport("user32.dll",CharSet=CharSet.Unicode)] static extern IntPtr SendMessageTimeout(IntPtr hwnd, uint message,
            IntPtr wp, IntPtr lp, uint flags, uint milliseconds, out IntPtr result);
        [DllImport("user32.dll",CharSet=CharSet.Unicode)] static extern IntPtr SendMessageTimeout(IntPtr hwnd, uint message,
            IntPtr wp, StringBuilder lp, uint flags, uint milliseconds, out IntPtr result);
        [DllImport("user32.dll")] static extern int GetDlgCtrlID(IntPtr hwnd);
        [DllImport("user32.dll")] static extern IntPtr GetParent(IntPtr hwnd);
        [DllImport("user32.dll")] static extern uint GetWindowThreadProcessId(IntPtr hwnd, out uint pid);
        [DllImport("user32.dll")] static extern bool IsWindowVisible(IntPtr hwnd);
        [DllImport("user32.dll")] static extern bool IsWindowEnabled(IntPtr hwnd);
        [DllImport("user32.dll")] static extern bool GetWindowRect(IntPtr hwnd, out Rect rect);
        [DllImport("user32.dll")] static extern IntPtr GetForegroundWindow();
        [DllImport("user32.dll")] static extern bool SetForegroundWindow(IntPtr hwnd);
        [DllImport("user32.dll")] static extern int GetWindowLong(IntPtr hwnd, int index);
        [DllImport("user32.dll")] static extern bool SetWindowPos(IntPtr hwnd, IntPtr after, int x, int y, int w, int h, uint flags);
        [DllImport("user32.dll")] static extern bool PostMessage(IntPtr hwnd,uint message,IntPtr wp,IntPtr lp);
        [DllImport("user32.dll")] static extern bool GetCursorPos(out Point point);
        [DllImport("user32.dll")] static extern bool SetCursorPos(int x, int y);
        [DllImport("user32.dll")] static extern void mouse_event(uint flags, uint dx, uint dy, uint data, IntPtr extra);
        [DllImport("user32.dll")] static extern int GetMenuItemCount(IntPtr menu);
        [DllImport("user32.dll",CharSet=CharSet.Unicode)] static extern int GetMenuString(IntPtr menu, uint item, StringBuilder data,
            int length, uint flags);
        [DllImport("user32.dll")] static extern uint GetMenuItemID(IntPtr menu, int item);
        [DllImport("user32.dll")] static extern bool GetMenuItemRect(IntPtr owner, IntPtr menu, uint item, out Rect rect);
        [DllImport("kernel32.dll")] static extern IntPtr OpenProcess(uint access, bool inherit, uint process);
        [DllImport("kernel32.dll")] static extern IntPtr VirtualAllocEx(IntPtr process, IntPtr start, IntPtr size, uint type, uint access);
        [DllImport("kernel32.dll")] static extern bool VirtualFreeEx(IntPtr process, IntPtr start, IntPtr size, uint type);
        [DllImport("kernel32.dll")] static extern bool CloseHandle(IntPtr handle);
        [DllImport("kernel32.dll")] static extern bool WriteProcessMemory(IntPtr process, IntPtr memory, ref TreeItem data,
            IntPtr size, out IntPtr wrote);
        [DllImport("kernel32.dll")] static extern bool WriteProcessMemory(IntPtr process, IntPtr memory, byte[] data,
            IntPtr size, out IntPtr wrote);
        [DllImport("kernel32.dll")] static extern bool ReadProcessMemory(IntPtr process, IntPtr memory, byte[] data,
            IntPtr size, out IntPtr read);

        static IntPtr Send(IntPtr hwnd,uint message,int wp,IntPtr lp) {
            IntPtr result;
            Require(SendMessageTimeout(hwnd,message,new IntPtr(wp),lp,0x2,2000,out result)!=IntPtr.Zero,
                "The native weld control did not respond to message "+message+".");
            return result;
        }

        static uint Owner(IntPtr hwnd) {
            uint pid;
            GetWindowThreadProcessId(hwnd,out pid);
            return pid;
        }

        static string WindowClass(IntPtr hwnd) {
            var value=new StringBuilder(64);
            GetClassName(hwnd,value,value.Capacity);
            return value.ToString();
        }

        static string ControlText(IntPtr hwnd) {
            var value=new StringBuilder(256);
            IntPtr ignored;
            SendMessageTimeout(hwnd,0x000d,new IntPtr(value.Capacity),value,0x2,2000,out ignored);
            return value.ToString();
        }

        static IntPtr[] Children(IntPtr root,string cls,int id) {
            var matches=new List<IntPtr>();
            EnumChildWindows(root,(hwnd,data)=>{
                if (IsWindowVisible(hwnd) && GetDlgCtrlID(hwnd)==id && WindowClass(hwnd)==cls)
                    matches.Add(hwnd);
                return true;
            },IntPtr.Zero);
            return matches.ToArray();
        }

        static IntPtr WaitFor(Func<IntPtr> find,string description) {
            var timeout=Stopwatch.StartNew();
            while (timeout.ElapsedMilliseconds<30000) {
                var found=find();
                if (found!=IntPtr.Zero) return found;
                Thread.Sleep(80);
            }
            throw new InvalidOperationException("SOLIDWORKS weld UI timed out after 30 s waiting for "+description+".");
        }

        static void Click(uint pid,int x,int y,bool right) {
            Require(Owner(GetForegroundWindow())==pid && SetCursorPos(x,y),"The weld PropertyManager lost desktop focus.");
            mouse_event(right ? 8u : 2u,0,0,0,IntPtr.Zero);
            mouse_event(right ? 16u : 4u,0,0,0,IntPtr.Zero);
        }

        static void OpenConnectionsMenu(IntPtr tree,uint pid) {
            var process=OpenProcess(0x0008|0x0010|0x0020,false,pid);
            Require(process!=IntPtr.Zero,"Cannot read the native Simulation tree controls.");
            var memory=IntPtr.Zero;
            try {
                memory=VirtualAllocEx(process,IntPtr.Zero,new IntPtr(4096),0x3000,4);
                Require(memory!=IntPtr.Zero,"Cannot obtain a buffer for the native Simulation tree.");
                var study=Send(tree,TreeNext,0,IntPtr.Zero);
                var text=new byte[512];
                int size=Marshal.SizeOf(typeof(TreeItem));
                IntPtr connection=IntPtr.Zero, transferred;
                for (var item=Send(tree,TreeNext,4,study); item!=IntPtr.Zero; item=Send(tree,TreeNext,1,item)) {
                    var query=new TreeItem {mask=1,item=item,text=IntPtr.Add(memory,128),textCapacity=text.Length/2};
                    Require(WriteProcessMemory(process,memory,ref query,new IntPtr(size),out transferred) &&
                        Send(tree,TreeGetItem,0,memory)!=IntPtr.Zero &&
                        ReadProcessMemory(process,query.text,text,new IntPtr(text.Length),out transferred),
                        "Cannot read an item in the native Simulation tree.");
                    string label=Encoding.Unicode.GetString(text).Split('\0')[0].Trim();
                    if (label=="Connections" || label=="连结" || label=="连接") { connection=item; break; }
                }
                Require(connection!=IntPtr.Zero,"Cannot identify the Connections folder in the active Simulation tree.");
                Send(tree,TreeEnsureVisible,0,connection);
                var key=BitConverter.GetBytes(connection.ToInt64());
                var bounds=new byte[16];
                Require(WriteProcessMemory(process,memory,key,new IntPtr(key.Length),out transferred) &&
                    Send(tree,TreeItemRect,1,memory)!=IntPtr.Zero &&
                    ReadProcessMemory(process,memory,bounds,new IntPtr(bounds.Length),out transferred),
                    "Cannot locate the Connections folder rectangle.");
                var center=new Point {x=(BitConverter.ToInt32(bounds,0)+BitConverter.ToInt32(bounds,8))/2,
                    y=(BitConverter.ToInt32(bounds,4)+BitConverter.ToInt32(bounds,12))/2};
                // Post directly to the verified tree. Screen mouse events can land
                // on a different monitor or another window while the menu opens.
                var point=new IntPtr((center.y<<16)|(center.x&0xffff));
                Require(Owner(tree)==pid && Owner(GetForegroundWindow())==pid &&
                    PostMessage(tree,0x0204,new IntPtr(2),point) && PostMessage(tree,0x0205,IntPtr.Zero,point),
                    "Cannot open the Connections folder menu in the active Simulation tree.");
            } finally {
                if (memory!=IntPtr.Zero) VirtualFreeEx(process,memory,IntPtr.Zero,0x8000);
                CloseHandle(process);
            }
        }

        static int OpenWeldPage(uint pid) {
            var popup=WaitFor(()=>{
                IntPtr item=IntPtr.Zero;
                EnumWindows((hwnd,data)=>{
                    if (Owner(hwnd)==pid && IsWindowVisible(hwnd) && WindowClass(hwnd)=="#32768") item=hwnd;
                    return item==IntPtr.Zero;
                },IntPtr.Zero);
                return item;
            },"the Connections menu");
            var menu=Send(popup,GetPopupMenu,0,IntPtr.Zero);
            var label=new StringBuilder(256);
            for (int index=0;index<GetMenuItemCount(menu);index++) {
                label.Clear();
                GetMenuString(menu,(uint)index,label,label.Capacity,0x0400);
                string plain=label.ToString().Replace("&","");
                if (!plain.StartsWith("Edge Weld",StringComparison.OrdinalIgnoreCase) &&
                        !plain.StartsWith("边焊缝",StringComparison.Ordinal)) continue;
                Rect bounds;
                Require(GetMenuItemRect(IntPtr.Zero,menu,(uint)index,out bounds),"Cannot locate the Edge Weld menu item.");
                int command=(int)GetMenuItemID(menu,index);
                Click(pid,(bounds.left+bounds.right)/2,(bounds.top+bounds.bottom)/2,false);
                return command;
            }
            throw new InvalidOperationException("The Connections menu has no identifiable Edge Weld command.");
        }

        static bool Selected(ISelectionMgr selection,int mark,object approved) {
            return selection.GetSelectedObjectCount2(mark)==1 && sw.IsSame(selection.GetSelectedObject6(1,mark),approved)==1;
        }

        public static object Create(IModelDoc2 doc,object[] approved) {
            var native=Process.GetProcessById(sw.GetProcessID());
            Require(native.ProcessName.Equals("SLDWORKS",StringComparison.OrdinalIgnoreCase) &&
                native.SessionId==Process.GetCurrentProcess().SessionId, "Unexpected native SOLIDWORKS session.");
            string revision=sw.RevisionNumber();
            Require(revision=="34.5.2" && sim.VersionNumber.ToString()=="891107",
                "Unqualified weld UI build. Use the native API or qualify this SOLIDWORKS / Simulation version.");
            Require(approved.Length==3 && approved[0] is IFace2 && approved[1] is IFace2 && approved[2] is IEdge,
                "Invalid weld selection order.");
            var window=WaitFor(()=>{native.Refresh();return native.MainWindowHandle;},"a visible interactive frame");
            uint pid=(uint)native.Id;
            IntPtr prior=GetForegroundWindow(), title=IntPtr.Zero;
            Point cursor;
            GetCursorPos(out cursor);
            bool lifted=(GetWindowLong(window,-20)&8)==0 && SetWindowPos(window,new IntPtr(-1),0,0,0,0,0x43);
            SetForegroundWindow(window);
            try {
                Rect layout;
                Require(GetWindowRect(window,out layout) && sw.IActiveDoc2.GetPathName()==doc.GetPathName(),
                    "Activate the private weld assembly in the interactive SOLIDWORKS window.");
                Require(Children(window,"ComboBox",StyleComboId).Length==0,"Close the open weld PropertyManager before creation.");
                var tree=WaitFor(()=>Children(window,"SysTreeView32",SimulationTreeId).SingleOrDefault(),"the Simulation tree");
                OpenConnectionsMenu(tree,pid);
                int command=OpenWeldPage(pid);
                var style=WaitFor(()=>Children(window,"ComboBox",StyleComboId).SingleOrDefault(),"the Edge Weld PropertyManager");
                title=WaitFor(()=>Children(window,"Button",WeldTitleId).SingleOrDefault(hwnd=>{
                    string label=ControlText(hwnd);
                    return label.StartsWith("Edge Weld",StringComparison.OrdinalIgnoreCase) ||
                           label.StartsWith("边焊缝",StringComparison.Ordinal);
                }),"the Edge Weld PropertyManager title");
                string language=ControlText(title).StartsWith("边焊缝",StringComparison.Ordinal) ? "zh" : "en";
                Require(IsWindowEnabled(style) && Send(style,0x0146,0,IntPtr.Zero).ToInt32()>0,
                    "The qualified weld style control is unavailable.");
                int choice=Send(style,0x0147,0,IntPtr.Zero).ToInt32();
                if (choice!=0) {
                    Require(Send(style,0x014e,0,IntPtr.Zero)==IntPtr.Zero,"Cannot choose the double-sided fillet.");
                    Send(GetParent(style),0x0111,StyleComboId|(1<<16),style);
                }
                Require(Send(style,0x0147,0,IntPtr.Zero).ToInt32()==0 && sw.IActiveDoc2.GetPathName()==doc.GetPathName(),
                    "Double-sided fillet or active document changed before selection.");
                var selection=doc.ISelectionManager;
                int[] marks={1,8,16};
                for (int i=0;i<marks.Length;i++) {
                    int mark=marks[i];
                    if (selection.GetSelectedObjectCount2(mark)==0) {
                        var data=selection.CreateSelectData();
                        data.Mark=mark;
                        Require(((IEntity)approved[i]).Select4(true,data),"The weld page did not accept selection mark "+mark+".");
                    }
                    Require(Selected(selection,mark,approved[i]),"The native weld page selected a different entity at mark "+mark+".");
                }
                Require(selection.GetSelectedObjectCount2(-1)==3 && marks.Select((mark,i)=>Selected(selection,mark,approved[i])).All(ok=>ok),
                    "The weld page does not contain exactly the three approved selections.");
                var accept=Children(GetParent(title),"Button",AcceptId).SingleOrDefault();
                Require(accept!=IntPtr.Zero && IsWindowEnabled(accept),"The Edge Weld PropertyManager cannot accept the approved weld.");
                Send(accept,ButtonClick,0,IntPtr.Zero);
                WaitFor(()=>Children(window,"ComboBox",StyleComboId).Length==0 ? window : IntPtr.Zero,"the saved weld tree");
                return new {revision,language,style_index=0,timeout_ms=30000,menu_command=command,tree_control=SimulationTreeId,weld_style_control=StyleComboId,
                    accept_control=AcceptId,selection_marks=marks,window_px=new[]{layout.left,layout.top,layout.right-layout.left,layout.bottom-layout.top}};
            } finally {
                if (title!=IntPtr.Zero && IsWindowVisible(title)) {
                    var cancel=Children(GetParent(title),"Button",CancelId).SingleOrDefault();
                    if (cancel!=IntPtr.Zero) {
                        IntPtr ignored;
                        SendMessageTimeout(cancel,ButtonClick,IntPtr.Zero,IntPtr.Zero,0x2,2000,out ignored);
                    }
                }
                if (lifted) SetWindowPos(window,new IntPtr(-2),0,0,0,0,0x13);
                if (Owner(GetForegroundWindow())==pid) {
                    SetCursorPos(cursor.x,cursor.y);
                    if (prior!=IntPtr.Zero) SetForegroundWindow(prior);
                }
            }
        }
    }
}
