#!/usr/bin/env python3
"""PlugCensus — read-only REAPER project and installed plugin inventory scanner. Standard library only."""
from pathlib import Path
import re, csv, tkinter as tk, threading, queue, difflib, os, json, sys, subprocess
from tkinter import ttk, filedialog, messagebox

PLUGIN_TAGS = {'VST','VST3','CLAP','JS','AU','DX','LV2','ARA','VIDEO_EFFECT'}
PLUGIN_RE = re.compile(r'^\s*<(' + '|'.join(sorted(PLUGIN_TAGS)) + r')\s+(?:"([^"]+)"|([^\s>]+))', re.I)
NAME_RE = re.compile(r'^\s*NAME\s+(?:"([^"]+)"|(.+?))\s*$', re.I)
PLUGIN_EXTS = {'.dll', '.clap', '.vst3'}

# Persist scan folders and UI preferences locally in the user's profile.
def settings_file():
    base = os.environ.get('APPDATA') or str(Path.home())
    return Path(base) / 'ReaperPluginUsage' / 'settings.json'

def load_settings():
    try:
        with settings_file().open('r', encoding='utf-8') as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}

def save_settings(data):
    try:
        path = settings_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding='utf-8')
    except OSError:
        pass  # Keep the scanner usable even if settings cannot be saved.


def reveal_in_file_manager(path):
    """Show an item in the file manager (selected on Windows/macOS). Falls back to its folder."""
    p=Path(path); select=p.exists()
    if not select:
        p=p.parent  # the item is gone: open the folder that used to contain it
        if not p.exists(): return False
    try:
        if sys.platform.startswith('win'):
            subprocess.Popen(f'explorer /select,"{p}"' if select else f'explorer "{p}"')
        elif sys.platform=='darwin':
            subprocess.Popen(['open','-R',str(p)] if select else ['open',str(p)])
        else:
            subprocess.Popen(['xdg-open',str(p if p.is_dir() else p.parent)])
        return True
    except OSError:
        return False


def set_window_icon(root):
    # Works both from source and from a PyInstaller bundle (files unpacked in sys._MEIPASS).
    base = Path(getattr(sys, '_MEIPASS', Path(__file__).resolve().parent))
    try: root.iconbitmap(default=str(base / 'plugcensus.ico'))
    except Exception: pass  # Missing icon or non-Windows platform: keep the default.


def clean_name(tag, raw):
    raw = raw.strip().strip('"')
    raw = re.sub(r'^(?:VST3?|CLAP|JS|AU|DX|LV2|ARA|VIDEO_EFFECT)i?\s*:\s*', '', raw, flags=re.I)  # "i" = instrument (VSTi:, VST3i:, CLAPi:...)
    return raw.strip() or f'(unnamed {tag})'


def reaper_resource_dirs():
    """Likely Windows REAPER resource directories (normal and portable installs)."""
    candidates=[]
    app=os.environ.get('APPDATA')
    if app: candidates.append(Path(app)/'REAPER')
    # Portable REAPER installations keep the resource path beside reaper.exe.
    for env_key in ('ProgramFiles','ProgramFiles(x86)'):
        base=os.environ.get(env_key)
        if base:
            candidates.extend([Path(base)/'REAPER',Path(base)/'REAPER (x64)'])
    return [p for p in candidates if p.is_dir()]


def load_reaper_vst_cache():
    """Map plugin binary filenames to REAPER's VST2 numeric IDs and cached names."""
    cache={}
    for folder in reaper_resource_dirs():
        for filename in ('reaper-vstplugins64.ini','reaper-vstplugins.ini'):
            file=folder/filename
            try:
                for line in file.read_text(encoding='utf-8',errors='replace').splitlines():
                    # Typical entry: plugin.dll=HASH,DECIMAL_ID,Plugin Name
                    m=re.match(r'^([^=]+)=([^,]+),([^,]+),(.+)$',line.strip())
                    if not m: continue
                    library,hash_value,numeric_id,display=m.groups()
                    cache[Path(library).name.lower()]={
                        'hash':hash_value.strip(), 'numeric_id':numeric_id.strip(),
                        'name':display.strip()
                    }
            except OSError:
                pass
    return cache


def parse_plugin_header(line, tag):
    """Extract the header's label, library filename and any VST3 class UID."""
    # RPP plugin headers use quoted strings and plain tokens; quoted values are preserved.
    body=line.strip()[1:]
    body=re.sub(r'^[A-Za-z0-9_]+\s+', '', body, count=1)
    tokens=re.findall(r'"([^"]*)"|(\S+)',body)
    fields=[a if a else b for a,b in tokens]
    label=fields[0] if fields else ''
    library=fields[1] if len(fields)>1 else ''
    uid_match=re.search(r'\{[0-9A-Fa-f]{32}\}',line)
    class_uid=uid_match.group(0).upper() if uid_match else ''
    # Some REAPER VST3 headers store the class UID appended to a decimal token.
    return label, library, class_uid


def parse_project(path, vst_cache=None):
    occurrences=[]
    vst_cache=vst_cache or {}
    try:
        lines=Path(path).read_text(encoding='utf-8',errors='replace').splitlines()
    except Exception as e:
        return occurrences, str(e)
    stack=[]; track_no=0; track_name=''; master_context=False
    for line in lines:
        stripped=line.strip()
        if stripped == '>':
            if stack:
                popped=stack.pop()
                if popped == 'TRACK': track_name=''; master_context=False
            continue
        if stripped.upper().startswith('<TRACK') and not stripped.upper().startswith('<TRACKFX'):
            track_no += 1; track_name=f'Track {track_no}'; master_context=False; stack.append('TRACK'); continue
        if stripped.upper().startswith('<MASTERFXCHAIN'):
            master_context=True; stack.append('MASTERFXCHAIN'); continue
        tag_match=re.match(r'^\s*<([A-Za-z0-9_]+)',line)
        current_track=('TRACK' in stack)
        current_master=('MASTERFXCHAIN' in stack) or master_context
        name_match=NAME_RE.match(line)
        if name_match and current_track and not any(x in stack for x in ('FXCHAIN','FXCHAIN_REC','ITEM')):
            track_name=(name_match.group(1) or name_match.group(2) or '').strip().strip('"') or track_name
        plugin_match=PLUGIN_RE.match(line)
        if plugin_match:
            tag=plugin_match.group(1).upper(); raw=plugin_match.group(2) or plugin_match.group(3) or ''
            plugin=clean_name(tag,raw)
            label,library,class_uid=parse_plugin_header(line,tag)
            project_format=project_plugin_format(tag,label,library)
            lib_key=Path(library).name.lower() if library else ''
            cache_entry=vst_cache.get(lib_key,{})
            # Stable keys prefer VST3 class IDs, then REAPER's VST2 numeric IDs
            # from its cache, then a library filename, then a normalized name.
            if class_uid:
                plugin_key=f'VST3_UID:{class_uid}'
                identity_type='VST3 class UID'
                identity_value=class_uid
            elif project_format == 'VST2' and cache_entry.get('numeric_id'):
                # REAPER's numeric VST cache IDs identify VST2 plugins only.
                plugin_key=f'VST_CACHE_ID:{cache_entry["numeric_id"]}:{lib_key}'
                identity_type='REAPER VST cache ID'
                identity_value=cache_entry['numeric_id']
            elif library:
                plugin_key=f'{project_format}_LIB:{lib_key}'
                identity_type='Library filename'
                identity_value=library
            else:
                plugin_key=f'{project_format}_NAME:{norm(plugin)}'
                identity_type='Name fallback'
                identity_value=plugin
            if current_track:
                chain='Item FX' if 'ITEM' in stack else ('Record/Input FX' if 'FXCHAIN_REC' in stack else ('Track FX' if 'FXCHAIN' in stack else 'FX'))
                owner=track_name or f'Track {track_no}'
            elif current_master:
                chain='Master FX'; owner='MASTER'
            else:
                chain='Item FX' if 'ITEM' in stack else 'Other FX'; owner='Project/Item'
            occurrences.append({'plugin':plugin,'plugin_key':plugin_key,'plugin_id':identity_value,
                'identity_type':identity_type,'library':library,'class_uid':class_uid,
                'format':project_format,'track':owner,'chain':chain,'project':str(path)})
        if tag_match:
            tag=tag_match.group(1).upper()
            if tag != 'TRACK' and tag != 'MASTERFXCHAIN': stack.append(tag)
    return occurrences, None


def default_plugin_dirs():
    pf=os.environ.get('ProgramFiles',r'C:\Program Files')
    pfx=os.environ.get('ProgramFiles(x86)',r'C:\Program Files (x86)')
    app=os.environ.get('APPDATA','')
    local=os.environ.get('LOCALAPPDATA','')
    candidates=[
        Path(pf)/'Common Files'/'VST3',
        Path(pf)/'Common Files'/'VST2',
        Path(pf)/'VSTPlugins',
        Path(pf)/'Steinberg'/'VSTPlugins',
        Path(pfx)/'Common Files'/'VST3',
        Path(pfx)/'Common Files'/'VST2',
        Path(pfx)/'VSTPlugins',
        Path(pfx)/'Steinberg'/'VSTPlugins',
    ]
    if app: candidates.append(Path(app)/'CLAP')
    if local: candidates.append(Path(local)/'Programs'/'Common'/'CLAP')
    return [str(p) for p in candidates if p.exists()]


def is_vst2_dll(path):
    """Check a Windows PE DLL for the characteristic VST2 VSTPluginMain export.

    The file is parsed without loading or executing it. If the PE structure is
    missing, malformed, or does not export VSTPluginMain, return False.
    """
    try:
        data=Path(path).read_bytes()
        if len(data)<64 or data[:2]!=b'MZ':
            return False
        pe_offset=int.from_bytes(data[0x3C:0x40],'little')
        if pe_offset<64 or pe_offset+24>len(data) or data[pe_offset:pe_offset+4]!=b'PE\0\0':
            return False

        coff=pe_offset+4
        section_count=int.from_bytes(data[coff+2:coff+4],'little')
        optional_size=int.from_bytes(data[coff+16:coff+18],'little')
        optional=coff+20
        if optional+optional_size>len(data) or optional_size<2:
            return False
        magic=int.from_bytes(data[optional:optional+2],'little')
        if magic==0x10B:       # PE32
            directory_offset=optional+96
        elif magic==0x20B:     # PE32+
            directory_offset=optional+112
        else:
            return False
        if directory_offset+8>optional+optional_size:
            return False
        export_rva=int.from_bytes(data[directory_offset:directory_offset+4],'little')
        if not export_rva:
            return False

        section_table=optional+optional_size
        sections=[]
        for i in range(section_count):
            off=section_table+i*40
            if off+40>len(data):
                return False
            virtual_size=int.from_bytes(data[off+8:off+12],'little')
            virtual_address=int.from_bytes(data[off+12:off+16],'little')
            raw_size=int.from_bytes(data[off+16:off+20],'little')
            raw_pointer=int.from_bytes(data[off+20:off+24],'little')
            sections.append((virtual_address,max(virtual_size,raw_size),raw_pointer,raw_size))

        def rva_to_offset(rva,size=1):
            for va,span,raw,raw_size in sections:
                if va<=rva and rva+size<=va+span:
                    offset=raw+(rva-va)
                    if offset+size<=len(data) and rva-va+size<=raw_size:
                        return offset
            return None

        export_offset=rva_to_offset(export_rva,40)
        if export_offset is None:
            return False
        number_of_names=int.from_bytes(data[export_offset+24:export_offset+28],'little')
        names_rva=int.from_bytes(data[export_offset+32:export_offset+36],'little')
        if not number_of_names or number_of_names>100000 or not names_rva:
            return False
        names_offset=rva_to_offset(names_rva,number_of_names*4)
        if names_offset is None:
            return False
        for i in range(number_of_names):
            name_rva=int.from_bytes(data[names_offset+i*4:names_offset+i*4+4],'little')
            name_offset=rva_to_offset(name_rva)
            if name_offset is None:
                continue
            end=data.find(b'\0',name_offset,min(len(data),name_offset+256))
            if end!=-1 and data[name_offset:end]==b'VSTPluginMain':
                return True
    except (OSError,ValueError,OverflowError):
        return False
    return False


def discover_plugins(folder):
    """Discover VST3 bundles/files, CLAP files and confirmed VST2 DLLs."""
    found=[]
    root=Path(folder)

    # A user may select the VST3 bundle itself as the scan folder.
    if root.is_dir() and root.suffix.lower()=='.vst3':
        return [{'name':root.stem,'format':'VST3','path':str(root)}]

    try:
        for p in root.rglob('*'):
            try:
                if p.is_dir() and p.suffix.lower()=='.vst3':
                    found.append({'name':p.stem,'format':'VST3','path':str(p)})
                    continue

                if not p.is_file() or p.suffix.lower() not in PLUGIN_EXTS:
                    continue

                ext=p.suffix.lower()
                if ext=='.vst3':
                    # A binary inside a .vst3 bundle is part of that bundle,
                    # not a second independently installed plugin.
                    if any(parent.suffix.lower()=='.vst3' for parent in p.parents):
                        continue
                    fmt='VST3'
                elif ext=='.clap':
                    fmt='CLAP'
                else:
                    fmt='VST2' if is_vst2_dll(p) else 'Unknown DLL'
                found.append({'name':p.stem,'format':fmt,'path':str(p)})
            except (OSError,PermissionError):
                # One inaccessible entry should not abort discovery of the folder.
                continue
    except (OSError,PermissionError):
        pass
    return found


def norm(s):
    s=s.lower()
    s=re.sub(r'\b(vst|vst2|vst3|clap|plugin|plug-in|audio|fx)\b',' ',s)
    return re.sub(r'[^a-z0-9]+','',s)

def norm_base_name(s):
    """Normalize a plugin name by removing trailing parenthetical metadata."""
    base=str(s or '').strip()
    while base.endswith(')'):
        depth=0
        opening=None
        for i in range(len(base)-1,-1,-1):
            if base[i]==')':
                depth+=1
            elif base[i]=='(':
                depth-=1
                if depth==0:
                    opening=i
                    break
        if opening is None:
            break
        base=base[:opening].rstrip()
    return norm(base)
def project_plugin_format(tag, label='', library=''):
    """Infer the actual plugin format from REAPER's tag and VST header metadata."""
    tag=(tag or '').upper()
    if tag == 'VST':
        # REAPER can serialize VST3 plugins under the generic <VST tag.
        if (label or '').strip().upper().startswith('VST3:'):
            return 'VST3'
        if Path(library or '').suffix.lower() == '.vst3':
            return 'VST3'
        return 'VST2'
    return tag


def compare_installed(installed, project_rows):
    """Compare plugins within format; allow strict Unknown-DLL-to-VST2 name matching."""
    rows=list(project_rows)
    for item in installed:
        item_format=(item.get('format') or '').upper()
        unknown_dll=(item_format=='UNKNOWN DLL')
        if item_format not in ('VST2','VST3','CLAP') and not unknown_dll:
            item['status']='No identity match'; item['matched']=''; item['match_type']='None'
            continue

        # An unclassified DLL may match VST2 only, and only by exact base name.
        target_format='VST2' if unknown_dll else item_format
        compatible_rows=[r for r in rows if project_plugin_format(r.get('format'))==target_format]
        used_libs={Path(r.get('library','')).name.lower() for r in compatible_rows if r.get('library')}
        used_ids={r.get('plugin_id','') for r in compatible_rows
                  if target_format=='VST2' and r.get('identity_type')=='REAPER VST cache ID'}
        used_names=[(r.get('plugin',''),norm(r.get('plugin',''))) for r in compatible_rows]
        lib=Path(item.get('path','')).name.lower()
        cache_entry=item.get('cache_entry',{})
        item_id=cache_entry.get('numeric_id','') if target_format=='VST2' and not unknown_dll else ''
        name_norm=norm_base_name(item.get('name','')) if unknown_dll else norm(item.get('name',''))

        if not unknown_dll and lib and lib in used_libs:
            item['status']='Used (library match)'; item['matched']=lib; item['match_type']='Library filename'
        elif not unknown_dll and item_id and item_id in used_ids:
            item['status']='Used (REAPER ID match)'; item['matched']=item_id; item['match_type']='REAPER VST cache ID'
        elif name_norm and any(name_norm==(norm_base_name(n) if unknown_dll else nn)
                               for n,nn in used_names if (norm_base_name(n) if unknown_dll else nn)):
            item['status']='Used (exact name match)'; item['matched']=next(
                n for n,nn in used_names if name_norm==(norm_base_name(n) if unknown_dll else nn))
            item['match_type']='Strict base-name match (Unknown DLL → VST2)' if unknown_dll else 'Name'
        elif not unknown_dll:
            best_name=''; best_score=0
            for name,nn in used_names:
                score=difflib.SequenceMatcher(None,name_norm,nn).ratio() if name_norm and nn else 0
                if score>best_score: best_score,best_name=score,name
            if best_score>=0.72:
                item['status']='Possible match'; item['matched']=best_name; item['match_type']='Fuzzy name'
            else:
                item['status']='No identity match'; item['matched']=''; item['match_type']='None'
        else:
            item['status']='No identity match'; item['matched']=''; item['match_type']='None'
    return installed


class App:
    def __init__(self, root):
        self.root=root; root.title(f'PlugCensus {globals().get("APP_VERSION", "dev")} — REAPER plugin usage & inventory'); set_window_icon(root); root.geometry('1200x760')
        self.settings=load_settings()
        saved_projects=self.settings.get('project_folders')
        if isinstance(saved_projects,list):
            self.project_dirs=[d for d in saved_projects if isinstance(d,str) and d.strip()]
        else:
            legacy=self.settings.get('project_folder','')
            self.project_dirs=[legacy] if isinstance(legacy,str) and legacy.strip() else []
        self.status=tk.StringVar(value='Choose a folder containing REAPER projects (.rpp).')
        self.rows=[]; self.project_files=[]; self.plugin_map={}; self.installed=[]; self.inventory=[]; self.inventory_by_iid={}; self.installed_scan_complete=False; self.scan_queue=queue.Queue(); self.scanning_projects=False; self.scanning_installed=False; self.status_parts={'projects':'','installed':''}; self.vst_cache=load_reaper_vst_cache()
        saved_dirs=self.settings.get('plugin_folders')
        self.plugin_dirs=[d for d in saved_dirs if isinstance(d,str)] if isinstance(saved_dirs,list) else default_plugin_dirs()
        self.inventory_sort_column=self.settings.get('inventory_sort_column','uses')
        if self.inventory_sort_column not in ('name','uses','installed','format'): self.inventory_sort_column='uses'
        self.inventory_sort_reverse=bool(self.settings.get('inventory_sort_reverse',True))
        self.search_var=tk.StringVar(); self._filter_job=None
        mid=ttk.Panedwindow(root,orient='horizontal'); mid.pack(fill='both',expand=True,padx=10,pady=10)
        left=ttk.Frame(mid); right=ttk.Frame(mid); mid.add(left,weight=2); mid.add(right,weight=3)

        project_folders=ttk.LabelFrame(left,text='Project folders',padding=6); project_folders.pack(fill='x',pady=(0,6))
        self.project_list=tk.Listbox(project_folders,height=3,exportselection=False); self.project_list.pack(fill='x')
        for folder in self.project_dirs: self.project_list.insert('end',folder)
        project_buttons=ttk.Frame(project_folders); project_buttons.pack(fill='x',pady=(4,0))
        self.add_project_btn=ttk.Button(project_buttons,text='Add folder…',command=self.add_project_dir); self.add_project_btn.pack(side='left')
        self.remove_project_btn=ttk.Button(project_buttons,text='Remove selected',command=self.remove_project_dir); self.remove_project_btn.pack(side='left',padx=4)
        self.scan_btn=ttk.Button(project_buttons,text='Scan',command=self.scan_projects); self.scan_btn.pack(side='left')

        plugin_folders=ttk.LabelFrame(left,text='Installed plugin folders',padding=6); plugin_folders.pack(fill='x',pady=(0,6))
        self.dir_list=tk.Listbox(plugin_folders,height=3,exportselection=False); self.dir_list.pack(fill='x')
        for folder in self.plugin_dirs: self.dir_list.insert('end',folder)
        dir_buttons=ttk.Frame(plugin_folders); dir_buttons.pack(fill='x',pady=(4,0))
        self.add_plugin_btn=ttk.Button(dir_buttons,text='Add folder…',command=self.add_plugin_dir); self.add_plugin_btn.pack(side='left')
        self.remove_plugin_btn=ttk.Button(dir_buttons,text='Remove selected',command=self.remove_plugin_dir); self.remove_plugin_btn.pack(side='left',padx=4)
        self.scan_inst_btn=ttk.Button(dir_buttons,text='Scan',command=self.scan_installed); self.scan_inst_btn.pack(side='left')
        search=ttk.Frame(left); search.pack(fill='x',pady=(0,4))
        ttk.Label(search,text='Search:').pack(side='left')
        self.search_entry=ttk.Entry(search,textvariable=self.search_var); self.search_entry.pack(side='left',fill='x',expand=True,padx=4)
        ttk.Button(search,text='✕',width=3,command=self.clear_search).pack(side='left')
        self.search_var.trace_add('write',lambda *_:self.schedule_filter())
        self.search_entry.bind('<Escape>',lambda e:self.clear_search())
        root.bind('<Control-f>',self.focus_search)
        ttk.Label(left,text='Plugin inventory (select an entry for details)').pack(anchor='w',pady=(0,4))
        self.plugins=ttk.Treeview(left,columns=('uses','installed','format'),show='tree headings',selectmode='browse')
        self.plugins.heading('#0',text='Plugin',command=lambda:self.sort_inventory('name'))
        self.plugins.heading('uses',text='Uses',command=lambda:self.sort_inventory('uses'))
        self.plugins.heading('installed',text='Installed',command=lambda:self.sort_inventory('installed'))
        self.plugins.heading('format',text='Format',command=lambda:self.sort_inventory('format'))
        self.plugins.column('#0',width=220); self.plugins.column('uses',width=55,anchor='center')
        self.plugins.column('installed',width=70,anchor='center'); self.plugins.column('format',width=100)
        self.plugins.pack(fill='both',expand=True); self.plugins.bind('<<TreeviewSelect>>',self.select_plugin)
        ttk.Label(right,text='Project occurrences / plugin details  (double-click or right-click a row: open location)').pack(anchor='w')
        cols=('project','track','chain','format')
        self.details=ttk.Treeview(right,columns=cols,show='headings')
        for c,title,w in [('project','Project',350),('track','Track',180),('chain','FX chain',110),('format','Format',75)]:
            self.details.heading(c,text=title); self.details.column(c,width=w,anchor='w')
        self.details.pack(fill='both',expand=True)
        self.details_paths={}; self._menu_path=''
        self.path_menu=tk.Menu(root,tearoff=0)
        self.path_menu.add_command(label='Open location…',command=self.open_location)
        self.path_menu.add_command(label='Copy path',command=self.copy_path)
        right_click=['<Button-3>']+(['<Button-2>'] if sys.platform=='darwin' else [])
        for seq in right_click:
            self.details.bind(seq,lambda e:self.popup_path_menu(e,self.details,self.details_paths.get))
            self.plugins.bind(seq,lambda e:self.popup_path_menu(e,self.plugins,self.path_for_plugin_row))
        self.details.bind('<Double-1>',self.open_details_location)
        bottom=ttk.Frame(root,padding=(10,4)); bottom.pack(fill='x')
        self.csv_btn=ttk.Button(bottom,text='Export project report CSV…',command=self.export_csv); self.csv_btn.pack(side='left')
        self.inventory_csv_btn=ttk.Button(bottom,text='Export inventory CSV…',command=self.export_inventory_csv); self.inventory_csv_btn.pack(side='left',padx=6)
        self.txt_btn=ttk.Button(bottom,text='Export plugin list TXT…',command=self.export_txt); self.txt_btn.pack(side='left')
        ttk.Label(bottom,textvariable=self.status).pack(side='left',padx=12)
        bars=ttk.Frame(root); bars.pack(fill='x',padx=10,pady=(0,8))
        ttk.Label(bars,text='Projects').pack(side='left')
        self.progress=ttk.Progressbar(bars,mode='determinate'); self.progress.pack(side='left',fill='x',expand=True,padx=(4,12))
        ttk.Label(bars,text='Installed').pack(side='left')
        self.inst_progress=ttk.Progressbar(bars,mode='determinate'); self.inst_progress.pack(side='left',fill='x',expand=True,padx=(4,0))
        ttk.Label(root,text='Read-only scan. Matches prefer plugin IDs/library names; names are fallback only. No project files are changed.',foreground='#666').pack(anchor='w',padx=10,pady=(0,8))
        self.update_inventory_headings()
        self.root.protocol('WM_DELETE_WINDOW', self.on_close)
        self.root.after(100,self.poll_queue)
    def save_settings(self):
        save_settings({
            'project_folders': list(self.project_dirs),
            'project_folder': self.project_dirs[0] if self.project_dirs else '',
            'plugin_folders': list(self.plugin_dirs),
            'inventory_sort_column': self.inventory_sort_column,
            'inventory_sort_reverse': self.inventory_sort_reverse,
        })
    def sort_inventory(self,column):
        if self.inventory_sort_column==column: self.inventory_sort_reverse=not self.inventory_sort_reverse
        else:
            self.inventory_sort_column=column
            self.inventory_sort_reverse=(column=='uses')
        self.populate_inventory()
        self.save_settings()

    def update_inventory_headings(self):
        labels={'name':'Plugin','uses':'Uses','installed':'Installed','format':'Format'}
        for column,label in labels.items():
            arrow=''
            if self.inventory_sort_column==column: arrow=' ▼' if self.inventory_sort_reverse else ' ▲'
            tree_column='#0' if column=='name' else column
            self.plugins.heading(tree_column,text=label+arrow,command=lambda c=column:self.sort_inventory(c))

    def ordered_inventory(self):
        col=self.inventory_sort_column
        def key(x):
            if col=='name': return x.get('name','').casefold()
            if col=='uses': return x.get('uses',0)
            if col=='installed': return -1 if x.get('installed') is None else int(x.get('installed'))
            return x.get('format','').casefold()
        return sorted(self.inventory,key=key,reverse=self.inventory_sort_reverse)

    def on_close(self):
        self.save_settings()
        self.root.destroy()
    def apply_inventory_sort(self):
        for item in self.ordered_inventory():
            iid=item['_iid']
            if self.plugin_matches(item['name']): self.plugins.move(iid,'','end')
            else: self.plugins.detach(iid)

    def plugin_matches(self,name):
        """Case-insensitive search: every word must appear, or the compact forms must match."""
        q=self.search_var.get().strip().lower()
        if not q: return True
        low=name.lower()
        if all(t in low for t in q.split()): return True
        compact=lambda x:re.sub(r'[^a-z0-9]+','',x)
        cq=compact(q)
        return bool(cq) and cq in compact(low)
    def schedule_filter(self):
        # Small debounce so typing stays smooth with large plugin lists.
        if self._filter_job: self.root.after_cancel(self._filter_job)
        self._filter_job=self.root.after(150,self.apply_filter)
    def apply_filter(self):
        self._filter_job=None
        self.populate_inventory()
    def clear_search(self):
        self.search_var.set(''); self.search_entry.focus_set()
    def focus_search(self,event=None):
        self.search_entry.focus_set(); self.search_entry.select_range(0,'end'); return 'break'
    def add_project_dir(self):
        if self.scanning_projects: return
        initial=self.project_dirs[-1] if self.project_dirs else str(Path.home())
        d=filedialog.askdirectory(title='Add REAPER project folder',initialdir=initial)
        if d:
            normalized=os.path.normcase(os.path.abspath(d))
            if not any(os.path.normcase(os.path.abspath(existing))==normalized for existing in self.project_dirs):
                self.project_dirs.append(d)
                self.project_list.insert('end',d)
                self.save_settings()
    def remove_project_dir(self):
        if self.scanning_projects: return
        selection=self.project_list.curselection()
        if selection:
            index=selection[0]
            self.project_dirs.pop(index)
            self.project_list.delete(index)
            self.save_settings()
    def add_plugin_dir(self):
        initial=self.plugin_dirs[-1] if self.plugin_dirs else str(Path.home())
        d=filedialog.askdirectory(title='Add plugin folder',initialdir=initial)
        if d and d not in self.plugin_dirs:
            self.plugin_dirs.append(d); self.dir_list.insert('end',d)
            self.save_settings()
    def remove_plugin_dir(self):
        sel=self.dir_list.curselection()
        if sel:
            idx=sel[0]; self.plugin_dirs.pop(idx); self.dir_list.delete(idx)
            self.save_settings()
    def scan_projects(self):
        if self.scanning_projects: return
        folders=[Path(folder) for folder in self.project_dirs if Path(folder).is_dir()]
        if not folders:
            messagebox.showerror('Folders required','Add at least one valid project folder first.')
            return
        self.save_settings()  # Remember all configured project folders before scanning.
        self.rows=[]; self.project_files=[]; self.plugin_map={}
        old_iids=list(self.inventory_by_iid)
        if old_iids: self.plugins.delete(*old_iids)
        self.inventory=[]; self.inventory_by_iid.clear()
        self.populate_inventory(); self.details.delete(*self.details.get_children())
        self.scan_errors=[]; self.scanning_projects=True; self.refresh_buttons()
        self.progress.config(mode='indeterminate',maximum=100,value=0); self.progress.start(10)
        self.set_status('projects','Searching for .rpp projects…')
        threading.Thread(target=self.scan_project_worker,args=(folders,),daemon=True).start()
    def scan_project_worker(self,folders):
        try:
            discovered={}
            for folder in folders:
                try:
                    for path in folder.rglob('*'):
                        if path.is_file() and path.suffix.lower()=='.rpp':
                            discovered.setdefault(os.path.normcase(os.path.abspath(path)),path)
                except OSError:
                    continue
            files=sorted(discovered.values(),key=lambda path:str(path).casefold())
            self.scan_queue.put(('project_start',len(files)))
            errors=[]
            for i,p in enumerate(files,1):
                occ,err=parse_project(p,self.vst_cache); self.scan_queue.put(('project',i,len(files),p,occ,err))
                if err: errors.append(f'{p}: {err}')
            self.scan_queue.put(('project_done',len(files),errors))
        except Exception as e: self.scan_queue.put(('fatal','projects',str(e)))
    def scan_installed(self):
        if self.scanning_installed: return
        self.save_settings()  # Persist the configured plugin folders before scanning.
        dirs=list(self.plugin_dirs)
        if not dirs: messagebox.showinfo('Folders required','Add at least one plugin folder.'); return
        self.scanning_installed=True; self.refresh_buttons()
        self.installed=[]; self.installed_scan_complete=False; self.details.delete(*self.details.get_children()); self.populate_inventory()
        self.inst_progress.config(mode='indeterminate',maximum=100,value=0); self.inst_progress.start(10)
        self.set_status('installed','Scanning plugin folders…')
        threading.Thread(target=self.scan_installed_worker,args=(dirs,),daemon=True).start()
    def scan_installed_worker(self,dirs):
        try:
            inventory=[]
            for d in dirs:
                path=Path(d)
                if not path.exists(): continue
                for item in discover_plugins(path):
                    item['cache_entry']=self.vst_cache.get(Path(item['path']).name.lower(),{})
                    inventory.append(item)
                self.scan_queue.put(('installed_progress',str(path),len(inventory)))
            # De-duplicate exact plugin paths
            seen=set(); unique=[]
            for x in inventory:
                key=x['path'].lower()
                if key not in seen: seen.add(key); unique.append(x)
            # The comparison with project data is done on the UI thread (finish_*_scan),
            # because the project scan may still be filling self.rows at the same time.
            self.scan_queue.put(('installed_done',unique))
        except Exception as e: self.scan_queue.put(('fatal','installed',str(e)))
    def refresh_buttons(self):
        # Each scan only locks the controls that depend on it, so the other one stays usable.
        off=lambda busy:'disabled' if busy else 'normal'
        for b in (self.scan_btn,self.add_project_btn,self.remove_project_btn,self.csv_btn,self.txt_btn): b.config(state=off(self.scanning_projects))
        for b in (self.scan_inst_btn,self.add_plugin_btn,self.remove_plugin_btn,self.inventory_csv_btn): b.config(state=off(self.scanning_installed))
    def set_status(self,part,text):
        # One status line shared by the two scans: "<projects> | <installed>".
        self.status_parts[part]=text
        self.status.set('   |   '.join(t for t in (self.status_parts['projects'],self.status_parts['installed']) if t))
    def inventory_summary(self):
        installed=sum(1 for x in self.inventory if x.get('installed'))
        used=sum(1 for x in self.inventory if x.get('uses',0)>0)
        return f'Inventory: {len(self.inventory)} plugins · {installed} installed · {used} used in projects'

    def finish_error(self,which,message):
        if which=='projects':
            self.scanning_projects=False; self.progress.stop(); self.progress.config(mode='determinate',value=0)
        else:
            self.scanning_installed=False; self.inst_progress.stop(); self.inst_progress.config(mode='determinate',value=0)
        self.refresh_buttons()
        self.set_status(which,f'{which.capitalize()} scan failed')
        messagebox.showerror('Scan failed',message)
    def poll_queue(self):
        try:
            for _ in range(8):
                msg=self.scan_queue.get_nowait(); kind=msg[0]
                if kind=='project_start':
                    total=msg[1]; self.progress.stop(); self.progress.config(mode='determinate',maximum=max(total,1),value=0)
                    self.set_status('projects',f'Found {total} projects — starting scan…')
                elif kind=='project':
                    _,i,total,p,occ,err=msg
                    if err: self.scan_errors.append(f'{p}: {err}')
                    else:
                        self.rows.extend(occ); self.project_files.append(p)
                        for row in occ:
                            key=row.get('plugin_key',row['plugin']); self.plugin_map.setdefault(key,[]).append(row)
                        self.populate_inventory()
                    self.progress.config(value=i); self.set_status('projects',f'Scanning project {i}/{total}: {p.name} · {len(self.plugin_map)} plugin names found')
                elif kind=='project_done':
                    _,total,errors=msg; self.finish_project_scan(total,errors)
                elif kind=='installed_progress':
                    _,path,count=msg; self.set_status('installed',f'Inspecting plugin files: {path} · {count} files discovered so far')
                elif kind=='installed_done':
                    self.installed=msg[1]; self.finish_installed_scan()
                elif kind=='fatal': self.finish_error(msg[1],msg[2])
        except queue.Empty: pass
        self.update_inventory_headings()
        self.root.protocol('WM_DELETE_WINDOW', self.on_close)
        self.root.after(100,self.poll_queue)
    def finish_project_scan(self,total,errors):
        self.scanning_projects=False; self.progress.stop(); self.progress.config(mode='determinate',value=total)
        self.refresh_buttons()
        self.set_status('projects',f'{total} projects scanned · {len(self.plugin_map)} plugin names · {len(self.rows)} instances'+(f' · {len(errors)} errors' if errors else ''))
        if not total: messagebox.showinfo('No projects','No .rpp projects found in that folder.')
        elif errors: messagebox.showwarning('Scan finished with errors','Some files could not be read:\n\n'+'\n'.join(errors[:8]))
        if self.installed_scan_complete:
            compare_installed(self.installed,self.rows)
            self.populate_inventory()
            self.set_status('installed',self.inventory_summary())
    def finish_installed_scan(self):
        self.installed_scan_complete=True
        self.scanning_installed=False; self.inst_progress.stop(); self.inst_progress.config(mode='determinate',value=100); self.refresh_buttons()
        if self.scanning_projects:
            # Matching needs complete project data: finish_project_scan will run the comparison.
            for x in self.installed: x.update(status='Awaiting project scan',matched='',match_type='')
            self.populate_inventory()
            self.set_status('installed',f'Installed scan: {len(self.installed)} entries found · waiting for project scan')
            return
        compare_installed(self.installed,self.rows)
        self.populate_inventory()
        self.set_status('installed',self.inventory_summary())
    def build_inventory(self):
        entries=[]
        claimed=set()
        for key,occurrences in self.plugin_map.items():
            first=occurrences[0]
            libraries={Path(r.get('library','')).name.casefold() for r in occurrences if r.get('library')}
            ids={r.get('plugin_id','') for r in occurrences if r.get('identity_type')=='REAPER VST cache ID' and r.get('plugin_id')}
            names={norm(r.get('plugin','')) for r in occurrences if norm(r.get('plugin',''))}
            match=None
            formats=sorted({project_plugin_format(r.get('format'))
                             for r in occurrences if r.get('format')})
            for item in self.installed:
                path=item.get('path','')
                item_format=item.get('format')
                unknown_dll=(item_format=='Unknown DLL')
                # Never bridge VST2/VST3/CLAP. Unknown DLLs may match VST2
                # only through an exact name after stripping parenthetical metadata.
                if unknown_dll:
                    if 'VST2' not in formats: continue
                elif item_format not in formats:
                    continue
                if item_format not in ('VST2','VST3','CLAP') and not unknown_dll: continue
                if path.casefold() in claimed: continue
                cache_id=item.get('cache_entry',{}).get('numeric_id','') if item_format=='VST2' else ''
                name_match=(norm_base_name(item.get('name','')) in
                            {norm_base_name(r.get('plugin','')) for r in occurrences if norm_base_name(r.get('plugin',''))}
                            if unknown_dll else norm(item.get('name','')) in names)
                if ((not unknown_dll and Path(path).name.casefold() in libraries) or
                    (not unknown_dll and cache_id and cache_id in ids) or name_match):
                    match=item; claimed.add(path.casefold()); break
            display_format=('VST2' if match and match.get('format')=='Unknown DLL'
                            else (match.get('format') if match else ', '.join(formats)))
            if display_format.startswith('VST2 ('):
                display_format='VST2'
            entries.append({'key':key,'name':first.get('plugin',key),'uses':len(occurrences),
                'installed':(bool(match) if self.installed_scan_complete else None),'format':display_format,
                'path':match.get('path','') if match else '', 'occurrences':occurrences})
        for n,item in enumerate(self.installed):
            if item.get('path','').casefold() not in claimed:
                display_format=item.get('format','')
                if display_format.startswith('VST2 ('):
                    display_format='VST2'
                entries.append({'key':'installed:'+str(n)+':'+item.get('path',''),
                    'name':item.get('name','(unnamed plugin)'),'uses':0,'installed':True,
                    'format':display_format,'path':item.get('path',''),'occurrences':[]})
        return entries

    def populate_inventory(self):
        selected=self.plugins.selection()
        selected_key=self.inventory_by_iid.get(selected[0],{}).get('key') if selected else None
        self.inventory=self.build_inventory()
        old_iids=list(self.inventory_by_iid)
        if old_iids: self.plugins.delete(*old_iids)
        self.inventory_by_iid={}
        for n,item in enumerate(self.ordered_inventory()):
            iid='plugin'+str(n); item['_iid']=iid; self.inventory_by_iid[iid]=item
            installed_label='—' if item['installed'] is None else ('Yes' if item['installed'] else 'No')
            self.plugins.insert('','end',iid=iid,text=item['name'],
                values=(item['uses'],installed_label,item['format']))
        self.apply_inventory_sort()
        self.update_inventory_headings()
        if selected_key:
            for iid,item in self.inventory_by_iid.items():
                if item.get('key')==selected_key:
                    self.plugins.selection_set(iid); break

    def select_plugin(self,event=None):
        sel=self.plugins.selection()
        if not sel: return
        item=self.inventory_by_iid.get(sel[0])
        if not item: return
        self.details.delete(*self.details.get_children()); self.details_paths.clear()
        for row in sorted(item.get('occurrences',[]),key=lambda r:(r['project'].casefold(),r['track'])):
            rid=self.details.insert('','end',values=(Path(row['project']).name,row['track'],row['chain'],row['format']))
            self.details_paths[rid]=row['project']
        if item.get('path'):
            label='Not used in scanned projects' if not item.get('occurrences') else 'Installed at'
            rid=self.details.insert('','end',values=(label,item['path'],'Installed plugin',item.get('format','')))
            self.details_paths[rid]=item['path']

    def path_for_plugin_row(self,iid):
        item=self.inventory_by_iid.get(iid)
        return item.get('path','') if item else ''

    def popup_path_menu(self,event,tree,resolver):
        iid=tree.identify_row(event.y)
        if not iid: return
        tree.selection_set(iid)
        self._menu_path=resolver(iid) or ''
        try: self.path_menu.tk_popup(event.x_root,event.y_root)
        finally: self.path_menu.grab_release()
    def open_details_location(self,event):
        iid=self.details.identify_row(event.y)
        if iid: self.open_location(self.details_paths.get(iid,''))
    def open_location(self,path=None):
        path=self._menu_path if path is None else path
        if not path:
            messagebox.showinfo('Location unknown','No file location is known for this item.\nRun "Scan installed plugins" to resolve plugin paths.'); return
        if not reveal_in_file_manager(path):
            messagebox.showwarning('Cannot open location',f'This location no longer exists:\n{path}')
    def copy_path(self):
        if not self._menu_path: return
        self.root.clipboard_clear(); self.root.clipboard_append(self._menu_path)
        self.status.set(f'Path copied: {self._menu_path}')
    def export_csv(self):
        if not self.rows: messagebox.showinfo('Nothing to export','Scan projects first.'); return
        path=filedialog.asksaveasfilename(defaultextension='.csv',filetypes=[('CSV','*.csv')],title='Export plugin usage report')
        if not path: return
        with open(path,'w',newline='',encoding='utf-8-sig') as f:
            w=csv.DictWriter(f,fieldnames=['plugin','plugin_key','plugin_id','identity_type','library','class_uid','format','track','chain','project']); w.writeheader(); w.writerows(self.rows)
        messagebox.showinfo('Export complete',f'CSV saved to:\n{path}')
    def export_inventory_csv(self):
        if not self.inventory:
            messagebox.showinfo('Nothing to export','Scan projects or installed plugins first.'); return
        path=filedialog.asksaveasfilename(defaultextension='.csv',filetypes=[('CSV','*.csv')],title='Export plugin inventory')
        if not path: return
        fields=['name','uses','installed','format','path']
        with open(path,'w',newline='',encoding='utf-8-sig') as f:
            w=csv.DictWriter(f,fieldnames=fields); w.writeheader()
            w.writerows({'name':x['name'],'uses':x['uses'],'installed':('' if x['installed'] is None else ('Yes' if x['installed'] else 'No')),'format':x['format'],'path':x['path']} for x in self.inventory)
        messagebox.showinfo('Export complete',f'CSV saved to:\n{path}')

    def export_txt(self):
        if not self.inventory: messagebox.showinfo('Nothing to export','Scan projects or installed plugins first.'); return
        path=filedialog.asksaveasfilename(defaultextension='.txt',filetypes=[('Text','*.txt')],title='Export plugin list')
        if not path: return
        with open(path,'w',encoding='utf-8') as f:
            f.write('REAPER plugin usage summary\n')
            f.write(f'Projects scanned: {len(self.project_files)}\n\n')
            for item in sorted(self.inventory,key=lambda x:x['name'].casefold()):
                f.write(f"{item['name']} — {item['uses']} use(s) · Installed: {'Unknown' if item['installed'] is None else ('Yes' if item['installed'] else 'No')} · {item['format']}\n")
        messagebox.showinfo('Export complete',f'Text report saved to:\n{path}')

if __name__=='__main__':
    root=tk.Tk(); App(root); root.mainloop(),'',str(s or '')).strip()
    return norm(base)


def project_plugin_format(tag, label='', library=''):
    """Infer the actual plugin format from REAPER's tag and VST header metadata."""
    tag=(tag or '').upper()
    if tag == 'VST':
        # REAPER can serialize VST3 plugins under the generic <VST tag.
        if (label or '').strip().upper().startswith('VST3:'):
            return 'VST3'
        if Path(library or '').suffix.lower() == '.vst3':
            return 'VST3'
        return 'VST2'
    return tag


def compare_installed(installed, project_rows):
    """Compare plugins only within the same format; names never bridge VST2/VST3."""
    rows=list(project_rows)
    for item in installed:
        item_format=(item.get('format') or '').upper()
        # Unknown DLLs cannot be confidently matched to a REAPER plugin entry.
        if item_format not in ('VST2','VST3','CLAP'):
            item['status']='No identity match'; item['matched']=''; item['match_type']='None'
            continue

        # Format filtering must happen before every identity/name fallback.
        compatible_rows=[r for r in rows if project_plugin_format(r.get('format'))==item_format]
        used_libs={Path(r.get('library','')).name.lower() for r in compatible_rows if r.get('library')}
        used_ids={r.get('plugin_id','') for r in compatible_rows
                  if item_format=='VST2' and r.get('identity_type')=='REAPER VST cache ID'}
        used_names=[(r.get('plugin',''),norm(r.get('plugin',''))) for r in compatible_rows]
        lib=Path(item.get('path','')).name.lower()
        cache_entry=item.get('cache_entry',{})
        item_id=cache_entry.get('numeric_id','') if item_format=='VST2' else ''
        name_norm=norm(item.get('name',''))

        # Installed binary basename and VST2 cache ID are strongest where available.
        if lib and lib in used_libs:
            item['status']='Used (library match)'; item['matched']=lib; item['match_type']='Library filename'
        elif item_id and item_id in used_ids:
            item['status']='Used (REAPER ID match)'; item['matched']=item_id; item['match_type']='REAPER VST cache ID'
        elif name_norm and any(name_norm==nn for _,nn in used_names if nn):
            item['status']='Used (exact name match)'; item['matched']=next(n for n,nn in used_names if nn==name_norm); item['match_type']='Name'
        else:
            best_name=''; best_score=0
            for name,nn in used_names:
                score=difflib.SequenceMatcher(None,name_norm,nn).ratio() if name_norm and nn else 0
                if score>best_score: best_score,best_name=score,name
            if best_score>=0.72:
                item['status']='Possible match'; item['matched']=best_name; item['match_type']='Fuzzy name'
            else:
                item['status']='No identity match'; item['matched']=''; item['match_type']='None'
    return installed


class App:
    def __init__(self, root):
        self.root=root; root.title(f'PlugCensus {globals().get("APP_VERSION", "dev")} — REAPER plugin usage & inventory'); set_window_icon(root); root.geometry('1200x760')
        self.settings=load_settings()
        saved_projects=self.settings.get('project_folders')
        if isinstance(saved_projects,list):
            self.project_dirs=[d for d in saved_projects if isinstance(d,str) and d.strip()]
        else:
            legacy=self.settings.get('project_folder','')
            self.project_dirs=[legacy] if isinstance(legacy,str) and legacy.strip() else []
        self.status=tk.StringVar(value='Choose a folder containing REAPER projects (.rpp).')
        self.rows=[]; self.project_files=[]; self.plugin_map={}; self.installed=[]; self.inventory=[]; self.inventory_by_iid={}; self.installed_scan_complete=False; self.scan_queue=queue.Queue(); self.scanning_projects=False; self.scanning_installed=False; self.status_parts={'projects':'','installed':''}; self.vst_cache=load_reaper_vst_cache()
        saved_dirs=self.settings.get('plugin_folders')
        self.plugin_dirs=[d for d in saved_dirs if isinstance(d,str)] if isinstance(saved_dirs,list) else default_plugin_dirs()
        self.inventory_sort_column=self.settings.get('inventory_sort_column','uses')
        if self.inventory_sort_column not in ('name','uses','installed','format'): self.inventory_sort_column='uses'
        self.inventory_sort_reverse=bool(self.settings.get('inventory_sort_reverse',True))
        self.search_var=tk.StringVar(); self._filter_job=None
        mid=ttk.Panedwindow(root,orient='horizontal'); mid.pack(fill='both',expand=True,padx=10,pady=10)
        left=ttk.Frame(mid); right=ttk.Frame(mid); mid.add(left,weight=2); mid.add(right,weight=3)

        project_folders=ttk.LabelFrame(left,text='Project folders',padding=6); project_folders.pack(fill='x',pady=(0,6))
        self.project_list=tk.Listbox(project_folders,height=3,exportselection=False); self.project_list.pack(fill='x')
        for folder in self.project_dirs: self.project_list.insert('end',folder)
        project_buttons=ttk.Frame(project_folders); project_buttons.pack(fill='x',pady=(4,0))
        self.add_project_btn=ttk.Button(project_buttons,text='Add folder…',command=self.add_project_dir); self.add_project_btn.pack(side='left')
        self.remove_project_btn=ttk.Button(project_buttons,text='Remove selected',command=self.remove_project_dir); self.remove_project_btn.pack(side='left',padx=4)
        self.scan_btn=ttk.Button(project_buttons,text='Scan',command=self.scan_projects); self.scan_btn.pack(side='left')

        plugin_folders=ttk.LabelFrame(left,text='Installed plugin folders',padding=6); plugin_folders.pack(fill='x',pady=(0,6))
        self.dir_list=tk.Listbox(plugin_folders,height=3,exportselection=False); self.dir_list.pack(fill='x')
        for folder in self.plugin_dirs: self.dir_list.insert('end',folder)
        dir_buttons=ttk.Frame(plugin_folders); dir_buttons.pack(fill='x',pady=(4,0))
        self.add_plugin_btn=ttk.Button(dir_buttons,text='Add folder…',command=self.add_plugin_dir); self.add_plugin_btn.pack(side='left')
        self.remove_plugin_btn=ttk.Button(dir_buttons,text='Remove selected',command=self.remove_plugin_dir); self.remove_plugin_btn.pack(side='left',padx=4)
        self.scan_inst_btn=ttk.Button(dir_buttons,text='Scan',command=self.scan_installed); self.scan_inst_btn.pack(side='left')
        search=ttk.Frame(left); search.pack(fill='x',pady=(0,4))
        ttk.Label(search,text='Search:').pack(side='left')
        self.search_entry=ttk.Entry(search,textvariable=self.search_var); self.search_entry.pack(side='left',fill='x',expand=True,padx=4)
        ttk.Button(search,text='✕',width=3,command=self.clear_search).pack(side='left')
        self.search_var.trace_add('write',lambda *_:self.schedule_filter())
        self.search_entry.bind('<Escape>',lambda e:self.clear_search())
        root.bind('<Control-f>',self.focus_search)
        ttk.Label(left,text='Plugin inventory (select an entry for details)').pack(anchor='w',pady=(0,4))
        self.plugins=ttk.Treeview(left,columns=('uses','installed','format'),show='tree headings',selectmode='browse')
        self.plugins.heading('#0',text='Plugin',command=lambda:self.sort_inventory('name'))
        self.plugins.heading('uses',text='Uses',command=lambda:self.sort_inventory('uses'))
        self.plugins.heading('installed',text='Installed',command=lambda:self.sort_inventory('installed'))
        self.plugins.heading('format',text='Format',command=lambda:self.sort_inventory('format'))
        self.plugins.column('#0',width=220); self.plugins.column('uses',width=55,anchor='center')
        self.plugins.column('installed',width=70,anchor='center'); self.plugins.column('format',width=100)
        self.plugins.pack(fill='both',expand=True); self.plugins.bind('<<TreeviewSelect>>',self.select_plugin)
        ttk.Label(right,text='Project occurrences / plugin details  (double-click or right-click a row: open location)').pack(anchor='w')
        cols=('project','track','chain','format')
        self.details=ttk.Treeview(right,columns=cols,show='headings')
        for c,title,w in [('project','Project',350),('track','Track',180),('chain','FX chain',110),('format','Format',75)]:
            self.details.heading(c,text=title); self.details.column(c,width=w,anchor='w')
        self.details.pack(fill='both',expand=True)
        self.details_paths={}; self._menu_path=''
        self.path_menu=tk.Menu(root,tearoff=0)
        self.path_menu.add_command(label='Open location…',command=self.open_location)
        self.path_menu.add_command(label='Copy path',command=self.copy_path)
        right_click=['<Button-3>']+(['<Button-2>'] if sys.platform=='darwin' else [])
        for seq in right_click:
            self.details.bind(seq,lambda e:self.popup_path_menu(e,self.details,self.details_paths.get))
            self.plugins.bind(seq,lambda e:self.popup_path_menu(e,self.plugins,self.path_for_plugin_row))
        self.details.bind('<Double-1>',self.open_details_location)
        bottom=ttk.Frame(root,padding=(10,4)); bottom.pack(fill='x')
        self.csv_btn=ttk.Button(bottom,text='Export project report CSV…',command=self.export_csv); self.csv_btn.pack(side='left')
        self.inventory_csv_btn=ttk.Button(bottom,text='Export inventory CSV…',command=self.export_inventory_csv); self.inventory_csv_btn.pack(side='left',padx=6)
        self.txt_btn=ttk.Button(bottom,text='Export plugin list TXT…',command=self.export_txt); self.txt_btn.pack(side='left')
        ttk.Label(bottom,textvariable=self.status).pack(side='left',padx=12)
        bars=ttk.Frame(root); bars.pack(fill='x',padx=10,pady=(0,8))
        ttk.Label(bars,text='Projects').pack(side='left')
        self.progress=ttk.Progressbar(bars,mode='determinate'); self.progress.pack(side='left',fill='x',expand=True,padx=(4,12))
        ttk.Label(bars,text='Installed').pack(side='left')
        self.inst_progress=ttk.Progressbar(bars,mode='determinate'); self.inst_progress.pack(side='left',fill='x',expand=True,padx=(4,0))
        ttk.Label(root,text='Read-only scan. Matches prefer plugin IDs/library names; names are fallback only. No project files are changed.',foreground='#666').pack(anchor='w',padx=10,pady=(0,8))
        self.update_inventory_headings()
        self.root.protocol('WM_DELETE_WINDOW', self.on_close)
        self.root.after(100,self.poll_queue)
    def save_settings(self):
        save_settings({
            'project_folders': list(self.project_dirs),
            'project_folder': self.project_dirs[0] if self.project_dirs else '',
            'plugin_folders': list(self.plugin_dirs),
            'inventory_sort_column': self.inventory_sort_column,
            'inventory_sort_reverse': self.inventory_sort_reverse,
        })
    def sort_inventory(self,column):
        if self.inventory_sort_column==column: self.inventory_sort_reverse=not self.inventory_sort_reverse
        else:
            self.inventory_sort_column=column
            self.inventory_sort_reverse=(column=='uses')
        self.populate_inventory()
        self.save_settings()

    def update_inventory_headings(self):
        labels={'name':'Plugin','uses':'Uses','installed':'Installed','format':'Format'}
        for column,label in labels.items():
            arrow=''
            if self.inventory_sort_column==column: arrow=' ▼' if self.inventory_sort_reverse else ' ▲'
            tree_column='#0' if column=='name' else column
            self.plugins.heading(tree_column,text=label+arrow,command=lambda c=column:self.sort_inventory(c))

    def ordered_inventory(self):
        col=self.inventory_sort_column
        def key(x):
            if col=='name': return x.get('name','').casefold()
            if col=='uses': return x.get('uses',0)
            if col=='installed': return -1 if x.get('installed') is None else int(x.get('installed'))
            return x.get('format','').casefold()
        return sorted(self.inventory,key=key,reverse=self.inventory_sort_reverse)

    def on_close(self):
        self.save_settings()
        self.root.destroy()
    def apply_inventory_sort(self):
        for item in self.ordered_inventory():
            iid=item['_iid']
            if self.plugin_matches(item['name']): self.plugins.move(iid,'','end')
            else: self.plugins.detach(iid)

    def plugin_matches(self,name):
        """Case-insensitive search: every word must appear, or the compact forms must match."""
        q=self.search_var.get().strip().lower()
        if not q: return True
        low=name.lower()
        if all(t in low for t in q.split()): return True
        compact=lambda x:re.sub(r'[^a-z0-9]+','',x)
        cq=compact(q)
        return bool(cq) and cq in compact(low)
    def schedule_filter(self):
        # Small debounce so typing stays smooth with large plugin lists.
        if self._filter_job: self.root.after_cancel(self._filter_job)
        self._filter_job=self.root.after(150,self.apply_filter)
    def apply_filter(self):
        self._filter_job=None
        self.populate_inventory()
    def clear_search(self):
        self.search_var.set(''); self.search_entry.focus_set()
    def focus_search(self,event=None):
        self.search_entry.focus_set(); self.search_entry.select_range(0,'end'); return 'break'
    def add_project_dir(self):
        if self.scanning_projects: return
        initial=self.project_dirs[-1] if self.project_dirs else str(Path.home())
        d=filedialog.askdirectory(title='Add REAPER project folder',initialdir=initial)
        if d:
            normalized=os.path.normcase(os.path.abspath(d))
            if not any(os.path.normcase(os.path.abspath(existing))==normalized for existing in self.project_dirs):
                self.project_dirs.append(d)
                self.project_list.insert('end',d)
                self.save_settings()
    def remove_project_dir(self):
        if self.scanning_projects: return
        selection=self.project_list.curselection()
        if selection:
            index=selection[0]
            self.project_dirs.pop(index)
            self.project_list.delete(index)
            self.save_settings()
    def add_plugin_dir(self):
        initial=self.plugin_dirs[-1] if self.plugin_dirs else str(Path.home())
        d=filedialog.askdirectory(title='Add plugin folder',initialdir=initial)
        if d and d not in self.plugin_dirs:
            self.plugin_dirs.append(d); self.dir_list.insert('end',d)
            self.save_settings()
    def remove_plugin_dir(self):
        sel=self.dir_list.curselection()
        if sel:
            idx=sel[0]; self.plugin_dirs.pop(idx); self.dir_list.delete(idx)
            self.save_settings()
    def scan_projects(self):
        if self.scanning_projects: return
        folders=[Path(folder) for folder in self.project_dirs if Path(folder).is_dir()]
        if not folders:
            messagebox.showerror('Folders required','Add at least one valid project folder first.')
            return
        self.save_settings()  # Remember all configured project folders before scanning.
        self.rows=[]; self.project_files=[]; self.plugin_map={}
        old_iids=list(self.inventory_by_iid)
        if old_iids: self.plugins.delete(*old_iids)
        self.inventory=[]; self.inventory_by_iid.clear()
        self.populate_inventory(); self.details.delete(*self.details.get_children())
        self.scan_errors=[]; self.scanning_projects=True; self.refresh_buttons()
        self.progress.config(mode='indeterminate',maximum=100,value=0); self.progress.start(10)
        self.set_status('projects','Searching for .rpp projects…')
        threading.Thread(target=self.scan_project_worker,args=(folders,),daemon=True).start()
    def scan_project_worker(self,folders):
        try:
            discovered={}
            for folder in folders:
                try:
                    for path in folder.rglob('*'):
                        if path.is_file() and path.suffix.lower()=='.rpp':
                            discovered.setdefault(os.path.normcase(os.path.abspath(path)),path)
                except OSError:
                    continue
            files=sorted(discovered.values(),key=lambda path:str(path).casefold())
            self.scan_queue.put(('project_start',len(files)))
            errors=[]
            for i,p in enumerate(files,1):
                occ,err=parse_project(p,self.vst_cache); self.scan_queue.put(('project',i,len(files),p,occ,err))
                if err: errors.append(f'{p}: {err}')
            self.scan_queue.put(('project_done',len(files),errors))
        except Exception as e: self.scan_queue.put(('fatal','projects',str(e)))
    def scan_installed(self):
        if self.scanning_installed: return
        self.save_settings()  # Persist the configured plugin folders before scanning.
        dirs=list(self.plugin_dirs)
        if not dirs: messagebox.showinfo('Folders required','Add at least one plugin folder.'); return
        self.scanning_installed=True; self.refresh_buttons()
        self.installed=[]; self.installed_scan_complete=False; self.details.delete(*self.details.get_children()); self.populate_inventory()
        self.inst_progress.config(mode='indeterminate',maximum=100,value=0); self.inst_progress.start(10)
        self.set_status('installed','Scanning plugin folders…')
        threading.Thread(target=self.scan_installed_worker,args=(dirs,),daemon=True).start()
    def scan_installed_worker(self,dirs):
        try:
            inventory=[]
            for d in dirs:
                path=Path(d)
                if not path.exists(): continue
                for item in discover_plugins(path):
                    item['cache_entry']=self.vst_cache.get(Path(item['path']).name.lower(),{})
                    inventory.append(item)
                self.scan_queue.put(('installed_progress',str(path),len(inventory)))
            # De-duplicate exact plugin paths
            seen=set(); unique=[]
            for x in inventory:
                key=x['path'].lower()
                if key not in seen: seen.add(key); unique.append(x)
            # The comparison with project data is done on the UI thread (finish_*_scan),
            # because the project scan may still be filling self.rows at the same time.
            self.scan_queue.put(('installed_done',unique))
        except Exception as e: self.scan_queue.put(('fatal','installed',str(e)))
    def refresh_buttons(self):
        # Each scan only locks the controls that depend on it, so the other one stays usable.
        off=lambda busy:'disabled' if busy else 'normal'
        for b in (self.scan_btn,self.add_project_btn,self.remove_project_btn,self.csv_btn,self.txt_btn): b.config(state=off(self.scanning_projects))
        for b in (self.scan_inst_btn,self.add_plugin_btn,self.remove_plugin_btn,self.inventory_csv_btn): b.config(state=off(self.scanning_installed))
    def set_status(self,part,text):
        # One status line shared by the two scans: "<projects> | <installed>".
        self.status_parts[part]=text
        self.status.set('   |   '.join(t for t in (self.status_parts['projects'],self.status_parts['installed']) if t))
    def inventory_summary(self):
        installed=sum(1 for x in self.inventory if x.get('installed'))
        used=sum(1 for x in self.inventory if x.get('uses',0)>0)
        return f'Inventory: {len(self.inventory)} plugins · {installed} installed · {used} used in projects'

    def finish_error(self,which,message):
        if which=='projects':
            self.scanning_projects=False; self.progress.stop(); self.progress.config(mode='determinate',value=0)
        else:
            self.scanning_installed=False; self.inst_progress.stop(); self.inst_progress.config(mode='determinate',value=0)
        self.refresh_buttons()
        self.set_status(which,f'{which.capitalize()} scan failed')
        messagebox.showerror('Scan failed',message)
    def poll_queue(self):
        try:
            for _ in range(8):
                msg=self.scan_queue.get_nowait(); kind=msg[0]
                if kind=='project_start':
                    total=msg[1]; self.progress.stop(); self.progress.config(mode='determinate',maximum=max(total,1),value=0)
                    self.set_status('projects',f'Found {total} projects — starting scan…')
                elif kind=='project':
                    _,i,total,p,occ,err=msg
                    if err: self.scan_errors.append(f'{p}: {err}')
                    else:
                        self.rows.extend(occ); self.project_files.append(p)
                        for row in occ:
                            key=row.get('plugin_key',row['plugin']); self.plugin_map.setdefault(key,[]).append(row)
                        self.populate_inventory()
                    self.progress.config(value=i); self.set_status('projects',f'Scanning project {i}/{total}: {p.name} · {len(self.plugin_map)} plugin names found')
                elif kind=='project_done':
                    _,total,errors=msg; self.finish_project_scan(total,errors)
                elif kind=='installed_progress':
                    _,path,count=msg; self.set_status('installed',f'Inspecting plugin files: {path} · {count} files discovered so far')
                elif kind=='installed_done':
                    self.installed=msg[1]; self.finish_installed_scan()
                elif kind=='fatal': self.finish_error(msg[1],msg[2])
        except queue.Empty: pass
        self.update_inventory_headings()
        self.root.protocol('WM_DELETE_WINDOW', self.on_close)
        self.root.after(100,self.poll_queue)
    def finish_project_scan(self,total,errors):
        self.scanning_projects=False; self.progress.stop(); self.progress.config(mode='determinate',value=total)
        self.refresh_buttons()
        self.set_status('projects',f'{total} projects scanned · {len(self.plugin_map)} plugin names · {len(self.rows)} instances'+(f' · {len(errors)} errors' if errors else ''))
        if not total: messagebox.showinfo('No projects','No .rpp projects found in that folder.')
        elif errors: messagebox.showwarning('Scan finished with errors','Some files could not be read:\n\n'+'\n'.join(errors[:8]))
        if self.installed_scan_complete:
            compare_installed(self.installed,self.rows)
            self.populate_inventory()
            self.set_status('installed',self.inventory_summary())
    def finish_installed_scan(self):
        self.installed_scan_complete=True
        self.scanning_installed=False; self.inst_progress.stop(); self.inst_progress.config(mode='determinate',value=100); self.refresh_buttons()
        if self.scanning_projects:
            # Matching needs complete project data: finish_project_scan will run the comparison.
            for x in self.installed: x.update(status='Awaiting project scan',matched='',match_type='')
            self.populate_inventory()
            self.set_status('installed',f'Installed scan: {len(self.installed)} entries found · waiting for project scan')
            return
        compare_installed(self.installed,self.rows)
        self.populate_inventory()
        self.set_status('installed',self.inventory_summary())
    def build_inventory(self):
        entries=[]
        claimed=set()
        for key,occurrences in self.plugin_map.items():
            first=occurrences[0]
            libraries={Path(r.get('library','')).name.casefold() for r in occurrences if r.get('library')}
            ids={r.get('plugin_id','') for r in occurrences if r.get('identity_type')=='REAPER VST cache ID' and r.get('plugin_id')}
            names={norm(r.get('plugin','')) for r in occurrences if norm(r.get('plugin',''))}
            match=None
            formats=sorted({project_plugin_format(r.get('format'))
                             for r in occurrences if r.get('format')})
            for item in self.installed:
                path=item.get('path','')
                # Never merge a VST2 project occurrence with a same-named VST3 (or vice versa).
                if item.get('format') not in formats: continue
                if item.get('format') not in ('VST2','VST3','CLAP'): continue
                if path.casefold() in claimed: continue
                cache_id=item.get('cache_entry',{}).get('numeric_id','') if item.get('format')=='VST2' else ''
                if (Path(path).name.casefold() in libraries or (cache_id and cache_id in ids) or
                    (norm(item.get('name','')) in names)):
                    match=item; claimed.add(path.casefold()); break
            display_format=match.get('format') if match else ', '.join(formats)
            if display_format.startswith('VST2 ('):
                display_format='VST2'
            entries.append({'key':key,'name':first.get('plugin',key),'uses':len(occurrences),
                'installed':(bool(match) if self.installed_scan_complete else None),'format':display_format,
                'path':match.get('path','') if match else '', 'occurrences':occurrences})
        for n,item in enumerate(self.installed):
            if item.get('path','').casefold() not in claimed:
                display_format=item.get('format','')
                if display_format.startswith('VST2 ('):
                    display_format='VST2'
                entries.append({'key':'installed:'+str(n)+':'+item.get('path',''),
                    'name':item.get('name','(unnamed plugin)'),'uses':0,'installed':True,
                    'format':display_format,'path':item.get('path',''),'occurrences':[]})
        return entries

    def populate_inventory(self):
        selected=self.plugins.selection()
        selected_key=self.inventory_by_iid.get(selected[0],{}).get('key') if selected else None
        self.inventory=self.build_inventory()
        old_iids=list(self.inventory_by_iid)
        if old_iids: self.plugins.delete(*old_iids)
        self.inventory_by_iid={}
        for n,item in enumerate(self.ordered_inventory()):
            iid='plugin'+str(n); item['_iid']=iid; self.inventory_by_iid[iid]=item
            installed_label='—' if item['installed'] is None else ('Yes' if item['installed'] else 'No')
            self.plugins.insert('','end',iid=iid,text=item['name'],
                values=(item['uses'],installed_label,item['format']))
        self.apply_inventory_sort()
        self.update_inventory_headings()
        if selected_key:
            for iid,item in self.inventory_by_iid.items():
                if item.get('key')==selected_key:
                    self.plugins.selection_set(iid); break

    def select_plugin(self,event=None):
        sel=self.plugins.selection()
        if not sel: return
        item=self.inventory_by_iid.get(sel[0])
        if not item: return
        self.details.delete(*self.details.get_children()); self.details_paths.clear()
        for row in sorted(item.get('occurrences',[]),key=lambda r:(r['project'].casefold(),r['track'])):
            rid=self.details.insert('','end',values=(Path(row['project']).name,row['track'],row['chain'],row['format']))
            self.details_paths[rid]=row['project']
        if item.get('path'):
            label='Not used in scanned projects' if not item.get('occurrences') else 'Installed at'
            rid=self.details.insert('','end',values=(label,item['path'],'Installed plugin',item.get('format','')))
            self.details_paths[rid]=item['path']

    def path_for_plugin_row(self,iid):
        item=self.inventory_by_iid.get(iid)
        return item.get('path','') if item else ''

    def popup_path_menu(self,event,tree,resolver):
        iid=tree.identify_row(event.y)
        if not iid: return
        tree.selection_set(iid)
        self._menu_path=resolver(iid) or ''
        try: self.path_menu.tk_popup(event.x_root,event.y_root)
        finally: self.path_menu.grab_release()
    def open_details_location(self,event):
        iid=self.details.identify_row(event.y)
        if iid: self.open_location(self.details_paths.get(iid,''))
    def open_location(self,path=None):
        path=self._menu_path if path is None else path
        if not path:
            messagebox.showinfo('Location unknown','No file location is known for this item.\nRun "Scan installed plugins" to resolve plugin paths.'); return
        if not reveal_in_file_manager(path):
            messagebox.showwarning('Cannot open location',f'This location no longer exists:\n{path}')
    def copy_path(self):
        if not self._menu_path: return
        self.root.clipboard_clear(); self.root.clipboard_append(self._menu_path)
        self.status.set(f'Path copied: {self._menu_path}')
    def export_csv(self):
        if not self.rows: messagebox.showinfo('Nothing to export','Scan projects first.'); return
        path=filedialog.asksaveasfilename(defaultextension='.csv',filetypes=[('CSV','*.csv')],title='Export plugin usage report')
        if not path: return
        with open(path,'w',newline='',encoding='utf-8-sig') as f:
            w=csv.DictWriter(f,fieldnames=['plugin','plugin_key','plugin_id','identity_type','library','class_uid','format','track','chain','project']); w.writeheader(); w.writerows(self.rows)
        messagebox.showinfo('Export complete',f'CSV saved to:\n{path}')
    def export_inventory_csv(self):
        if not self.inventory:
            messagebox.showinfo('Nothing to export','Scan projects or installed plugins first.'); return
        path=filedialog.asksaveasfilename(defaultextension='.csv',filetypes=[('CSV','*.csv')],title='Export plugin inventory')
        if not path: return
        fields=['name','uses','installed','format','path']
        with open(path,'w',newline='',encoding='utf-8-sig') as f:
            w=csv.DictWriter(f,fieldnames=fields); w.writeheader()
            w.writerows({'name':x['name'],'uses':x['uses'],'installed':('' if x['installed'] is None else ('Yes' if x['installed'] else 'No')),'format':x['format'],'path':x['path']} for x in self.inventory)
        messagebox.showinfo('Export complete',f'CSV saved to:\n{path}')

    def export_txt(self):
        if not self.inventory: messagebox.showinfo('Nothing to export','Scan projects or installed plugins first.'); return
        path=filedialog.asksaveasfilename(defaultextension='.txt',filetypes=[('Text','*.txt')],title='Export plugin list')
        if not path: return
        with open(path,'w',encoding='utf-8') as f:
            f.write('REAPER plugin usage summary\n')
            f.write(f'Projects scanned: {len(self.project_files)}\n\n')
            for item in sorted(self.inventory,key=lambda x:x['name'].casefold()):
                f.write(f"{item['name']} — {item['uses']} use(s) · Installed: {'Unknown' if item['installed'] is None else ('Yes' if item['installed'] else 'No')} · {item['format']}\n")
        messagebox.showinfo('Export complete',f'Text report saved to:\n{path}')

if __name__=='__main__':
    root=tk.Tk(); App(root); root.mainloop(), '', base).strip()
        if cleaned==base:
            break
        base=cleaned
    return norm(base)

def project_plugin_format(tag, label='', library=''):
    """Infer the actual plugin format from REAPER's tag and VST header metadata."""
    tag=(tag or '').upper()
    if tag == 'VST':
        # REAPER can serialize VST3 plugins under the generic <VST tag.
        if (label or '').strip().upper().startswith('VST3:'):
            return 'VST3'
        if Path(library or '').suffix.lower() == '.vst3':
            return 'VST3'
        return 'VST2'
    return tag


def compare_installed(installed, project_rows):
    """Compare plugins within format; allow strict Unknown-DLL-to-VST2 name matching."""
    rows=list(project_rows)
    for item in installed:
        item_format=(item.get('format') or '').upper()
        unknown_dll=(item_format=='UNKNOWN DLL')
        if item_format not in ('VST2','VST3','CLAP') and not unknown_dll:
            item['status']='No identity match'; item['matched']=''; item['match_type']='None'
            continue

        # An unclassified DLL may match VST2 only, and only by exact base name.
        target_format='VST2' if unknown_dll else item_format
        compatible_rows=[r for r in rows if project_plugin_format(r.get('format'))==target_format]
        used_libs={Path(r.get('library','')).name.lower() for r in compatible_rows if r.get('library')}
        used_ids={r.get('plugin_id','') for r in compatible_rows
                  if target_format=='VST2' and r.get('identity_type')=='REAPER VST cache ID'}
        used_names=[(r.get('plugin',''),norm(r.get('plugin',''))) for r in compatible_rows]
        lib=Path(item.get('path','')).name.lower()
        cache_entry=item.get('cache_entry',{})
        item_id=cache_entry.get('numeric_id','') if target_format=='VST2' and not unknown_dll else ''
        name_norm=norm_base_name(item.get('name','')) if unknown_dll else norm(item.get('name',''))

        if not unknown_dll and lib and lib in used_libs:
            item['status']='Used (library match)'; item['matched']=lib; item['match_type']='Library filename'
        elif not unknown_dll and item_id and item_id in used_ids:
            item['status']='Used (REAPER ID match)'; item['matched']=item_id; item['match_type']='REAPER VST cache ID'
        elif name_norm and any(name_norm==(norm_base_name(n) if unknown_dll else nn)
                               for n,nn in used_names if (norm_base_name(n) if unknown_dll else nn)):
            item['status']='Used (exact name match)'; item['matched']=next(
                n for n,nn in used_names if name_norm==(norm_base_name(n) if unknown_dll else nn))
            item['match_type']='Strict base-name match (Unknown DLL → VST2)' if unknown_dll else 'Name'
        elif not unknown_dll:
            best_name=''; best_score=0
            for name,nn in used_names:
                score=difflib.SequenceMatcher(None,name_norm,nn).ratio() if name_norm and nn else 0
                if score>best_score: best_score,best_name=score,name
            if best_score>=0.72:
                item['status']='Possible match'; item['matched']=best_name; item['match_type']='Fuzzy name'
            else:
                item['status']='No identity match'; item['matched']=''; item['match_type']='None'
        else:
            item['status']='No identity match'; item['matched']=''; item['match_type']='None'
    return installed


class App:
    def __init__(self, root):
        self.root=root; root.title(f'PlugCensus {globals().get("APP_VERSION", "dev")} — REAPER plugin usage & inventory'); set_window_icon(root); root.geometry('1200x760')
        self.settings=load_settings()
        saved_projects=self.settings.get('project_folders')
        if isinstance(saved_projects,list):
            self.project_dirs=[d for d in saved_projects if isinstance(d,str) and d.strip()]
        else:
            legacy=self.settings.get('project_folder','')
            self.project_dirs=[legacy] if isinstance(legacy,str) and legacy.strip() else []
        self.status=tk.StringVar(value='Choose a folder containing REAPER projects (.rpp).')
        self.rows=[]; self.project_files=[]; self.plugin_map={}; self.installed=[]; self.inventory=[]; self.inventory_by_iid={}; self.installed_scan_complete=False; self.scan_queue=queue.Queue(); self.scanning_projects=False; self.scanning_installed=False; self.status_parts={'projects':'','installed':''}; self.vst_cache=load_reaper_vst_cache()
        saved_dirs=self.settings.get('plugin_folders')
        self.plugin_dirs=[d for d in saved_dirs if isinstance(d,str)] if isinstance(saved_dirs,list) else default_plugin_dirs()
        self.inventory_sort_column=self.settings.get('inventory_sort_column','uses')
        if self.inventory_sort_column not in ('name','uses','installed','format'): self.inventory_sort_column='uses'
        self.inventory_sort_reverse=bool(self.settings.get('inventory_sort_reverse',True))
        self.search_var=tk.StringVar(); self._filter_job=None
        mid=ttk.Panedwindow(root,orient='horizontal'); mid.pack(fill='both',expand=True,padx=10,pady=10)
        left=ttk.Frame(mid); right=ttk.Frame(mid); mid.add(left,weight=2); mid.add(right,weight=3)

        project_folders=ttk.LabelFrame(left,text='Project folders',padding=6); project_folders.pack(fill='x',pady=(0,6))
        self.project_list=tk.Listbox(project_folders,height=3,exportselection=False); self.project_list.pack(fill='x')
        for folder in self.project_dirs: self.project_list.insert('end',folder)
        project_buttons=ttk.Frame(project_folders); project_buttons.pack(fill='x',pady=(4,0))
        self.add_project_btn=ttk.Button(project_buttons,text='Add folder…',command=self.add_project_dir); self.add_project_btn.pack(side='left')
        self.remove_project_btn=ttk.Button(project_buttons,text='Remove selected',command=self.remove_project_dir); self.remove_project_btn.pack(side='left',padx=4)
        self.scan_btn=ttk.Button(project_buttons,text='Scan',command=self.scan_projects); self.scan_btn.pack(side='left')

        plugin_folders=ttk.LabelFrame(left,text='Installed plugin folders',padding=6); plugin_folders.pack(fill='x',pady=(0,6))
        self.dir_list=tk.Listbox(plugin_folders,height=3,exportselection=False); self.dir_list.pack(fill='x')
        for folder in self.plugin_dirs: self.dir_list.insert('end',folder)
        dir_buttons=ttk.Frame(plugin_folders); dir_buttons.pack(fill='x',pady=(4,0))
        self.add_plugin_btn=ttk.Button(dir_buttons,text='Add folder…',command=self.add_plugin_dir); self.add_plugin_btn.pack(side='left')
        self.remove_plugin_btn=ttk.Button(dir_buttons,text='Remove selected',command=self.remove_plugin_dir); self.remove_plugin_btn.pack(side='left',padx=4)
        self.scan_inst_btn=ttk.Button(dir_buttons,text='Scan',command=self.scan_installed); self.scan_inst_btn.pack(side='left')
        search=ttk.Frame(left); search.pack(fill='x',pady=(0,4))
        ttk.Label(search,text='Search:').pack(side='left')
        self.search_entry=ttk.Entry(search,textvariable=self.search_var); self.search_entry.pack(side='left',fill='x',expand=True,padx=4)
        ttk.Button(search,text='✕',width=3,command=self.clear_search).pack(side='left')
        self.search_var.trace_add('write',lambda *_:self.schedule_filter())
        self.search_entry.bind('<Escape>',lambda e:self.clear_search())
        root.bind('<Control-f>',self.focus_search)
        ttk.Label(left,text='Plugin inventory (select an entry for details)').pack(anchor='w',pady=(0,4))
        self.plugins=ttk.Treeview(left,columns=('uses','installed','format'),show='tree headings',selectmode='browse')
        self.plugins.heading('#0',text='Plugin',command=lambda:self.sort_inventory('name'))
        self.plugins.heading('uses',text='Uses',command=lambda:self.sort_inventory('uses'))
        self.plugins.heading('installed',text='Installed',command=lambda:self.sort_inventory('installed'))
        self.plugins.heading('format',text='Format',command=lambda:self.sort_inventory('format'))
        self.plugins.column('#0',width=220); self.plugins.column('uses',width=55,anchor='center')
        self.plugins.column('installed',width=70,anchor='center'); self.plugins.column('format',width=100)
        self.plugins.pack(fill='both',expand=True); self.plugins.bind('<<TreeviewSelect>>',self.select_plugin)
        ttk.Label(right,text='Project occurrences / plugin details  (double-click or right-click a row: open location)').pack(anchor='w')
        cols=('project','track','chain','format')
        self.details=ttk.Treeview(right,columns=cols,show='headings')
        for c,title,w in [('project','Project',350),('track','Track',180),('chain','FX chain',110),('format','Format',75)]:
            self.details.heading(c,text=title); self.details.column(c,width=w,anchor='w')
        self.details.pack(fill='both',expand=True)
        self.details_paths={}; self._menu_path=''
        self.path_menu=tk.Menu(root,tearoff=0)
        self.path_menu.add_command(label='Open location…',command=self.open_location)
        self.path_menu.add_command(label='Copy path',command=self.copy_path)
        right_click=['<Button-3>']+(['<Button-2>'] if sys.platform=='darwin' else [])
        for seq in right_click:
            self.details.bind(seq,lambda e:self.popup_path_menu(e,self.details,self.details_paths.get))
            self.plugins.bind(seq,lambda e:self.popup_path_menu(e,self.plugins,self.path_for_plugin_row))
        self.details.bind('<Double-1>',self.open_details_location)
        bottom=ttk.Frame(root,padding=(10,4)); bottom.pack(fill='x')
        self.csv_btn=ttk.Button(bottom,text='Export project report CSV…',command=self.export_csv); self.csv_btn.pack(side='left')
        self.inventory_csv_btn=ttk.Button(bottom,text='Export inventory CSV…',command=self.export_inventory_csv); self.inventory_csv_btn.pack(side='left',padx=6)
        self.txt_btn=ttk.Button(bottom,text='Export plugin list TXT…',command=self.export_txt); self.txt_btn.pack(side='left')
        ttk.Label(bottom,textvariable=self.status).pack(side='left',padx=12)
        bars=ttk.Frame(root); bars.pack(fill='x',padx=10,pady=(0,8))
        ttk.Label(bars,text='Projects').pack(side='left')
        self.progress=ttk.Progressbar(bars,mode='determinate'); self.progress.pack(side='left',fill='x',expand=True,padx=(4,12))
        ttk.Label(bars,text='Installed').pack(side='left')
        self.inst_progress=ttk.Progressbar(bars,mode='determinate'); self.inst_progress.pack(side='left',fill='x',expand=True,padx=(4,0))
        ttk.Label(root,text='Read-only scan. Matches prefer plugin IDs/library names; names are fallback only. No project files are changed.',foreground='#666').pack(anchor='w',padx=10,pady=(0,8))
        self.update_inventory_headings()
        self.root.protocol('WM_DELETE_WINDOW', self.on_close)
        self.root.after(100,self.poll_queue)
    def save_settings(self):
        save_settings({
            'project_folders': list(self.project_dirs),
            'project_folder': self.project_dirs[0] if self.project_dirs else '',
            'plugin_folders': list(self.plugin_dirs),
            'inventory_sort_column': self.inventory_sort_column,
            'inventory_sort_reverse': self.inventory_sort_reverse,
        })
    def sort_inventory(self,column):
        if self.inventory_sort_column==column: self.inventory_sort_reverse=not self.inventory_sort_reverse
        else:
            self.inventory_sort_column=column
            self.inventory_sort_reverse=(column=='uses')
        self.populate_inventory()
        self.save_settings()

    def update_inventory_headings(self):
        labels={'name':'Plugin','uses':'Uses','installed':'Installed','format':'Format'}
        for column,label in labels.items():
            arrow=''
            if self.inventory_sort_column==column: arrow=' ▼' if self.inventory_sort_reverse else ' ▲'
            tree_column='#0' if column=='name' else column
            self.plugins.heading(tree_column,text=label+arrow,command=lambda c=column:self.sort_inventory(c))

    def ordered_inventory(self):
        col=self.inventory_sort_column
        def key(x):
            if col=='name': return x.get('name','').casefold()
            if col=='uses': return x.get('uses',0)
            if col=='installed': return -1 if x.get('installed') is None else int(x.get('installed'))
            return x.get('format','').casefold()
        return sorted(self.inventory,key=key,reverse=self.inventory_sort_reverse)

    def on_close(self):
        self.save_settings()
        self.root.destroy()
    def apply_inventory_sort(self):
        for item in self.ordered_inventory():
            iid=item['_iid']
            if self.plugin_matches(item['name']): self.plugins.move(iid,'','end')
            else: self.plugins.detach(iid)

    def plugin_matches(self,name):
        """Case-insensitive search: every word must appear, or the compact forms must match."""
        q=self.search_var.get().strip().lower()
        if not q: return True
        low=name.lower()
        if all(t in low for t in q.split()): return True
        compact=lambda x:re.sub(r'[^a-z0-9]+','',x)
        cq=compact(q)
        return bool(cq) and cq in compact(low)
    def schedule_filter(self):
        # Small debounce so typing stays smooth with large plugin lists.
        if self._filter_job: self.root.after_cancel(self._filter_job)
        self._filter_job=self.root.after(150,self.apply_filter)
    def apply_filter(self):
        self._filter_job=None
        self.populate_inventory()
    def clear_search(self):
        self.search_var.set(''); self.search_entry.focus_set()
    def focus_search(self,event=None):
        self.search_entry.focus_set(); self.search_entry.select_range(0,'end'); return 'break'
    def add_project_dir(self):
        if self.scanning_projects: return
        initial=self.project_dirs[-1] if self.project_dirs else str(Path.home())
        d=filedialog.askdirectory(title='Add REAPER project folder',initialdir=initial)
        if d:
            normalized=os.path.normcase(os.path.abspath(d))
            if not any(os.path.normcase(os.path.abspath(existing))==normalized for existing in self.project_dirs):
                self.project_dirs.append(d)
                self.project_list.insert('end',d)
                self.save_settings()
    def remove_project_dir(self):
        if self.scanning_projects: return
        selection=self.project_list.curselection()
        if selection:
            index=selection[0]
            self.project_dirs.pop(index)
            self.project_list.delete(index)
            self.save_settings()
    def add_plugin_dir(self):
        initial=self.plugin_dirs[-1] if self.plugin_dirs else str(Path.home())
        d=filedialog.askdirectory(title='Add plugin folder',initialdir=initial)
        if d and d not in self.plugin_dirs:
            self.plugin_dirs.append(d); self.dir_list.insert('end',d)
            self.save_settings()
    def remove_plugin_dir(self):
        sel=self.dir_list.curselection()
        if sel:
            idx=sel[0]; self.plugin_dirs.pop(idx); self.dir_list.delete(idx)
            self.save_settings()
    def scan_projects(self):
        if self.scanning_projects: return
        folders=[Path(folder) for folder in self.project_dirs if Path(folder).is_dir()]
        if not folders:
            messagebox.showerror('Folders required','Add at least one valid project folder first.')
            return
        self.save_settings()  # Remember all configured project folders before scanning.
        self.rows=[]; self.project_files=[]; self.plugin_map={}
        old_iids=list(self.inventory_by_iid)
        if old_iids: self.plugins.delete(*old_iids)
        self.inventory=[]; self.inventory_by_iid.clear()
        self.populate_inventory(); self.details.delete(*self.details.get_children())
        self.scan_errors=[]; self.scanning_projects=True; self.refresh_buttons()
        self.progress.config(mode='indeterminate',maximum=100,value=0); self.progress.start(10)
        self.set_status('projects','Searching for .rpp projects…')
        threading.Thread(target=self.scan_project_worker,args=(folders,),daemon=True).start()
    def scan_project_worker(self,folders):
        try:
            discovered={}
            for folder in folders:
                try:
                    for path in folder.rglob('*'):
                        if path.is_file() and path.suffix.lower()=='.rpp':
                            discovered.setdefault(os.path.normcase(os.path.abspath(path)),path)
                except OSError:
                    continue
            files=sorted(discovered.values(),key=lambda path:str(path).casefold())
            self.scan_queue.put(('project_start',len(files)))
            errors=[]
            for i,p in enumerate(files,1):
                occ,err=parse_project(p,self.vst_cache); self.scan_queue.put(('project',i,len(files),p,occ,err))
                if err: errors.append(f'{p}: {err}')
            self.scan_queue.put(('project_done',len(files),errors))
        except Exception as e: self.scan_queue.put(('fatal','projects',str(e)))
    def scan_installed(self):
        if self.scanning_installed: return
        self.save_settings()  # Persist the configured plugin folders before scanning.
        dirs=list(self.plugin_dirs)
        if not dirs: messagebox.showinfo('Folders required','Add at least one plugin folder.'); return
        self.scanning_installed=True; self.refresh_buttons()
        self.installed=[]; self.installed_scan_complete=False; self.details.delete(*self.details.get_children()); self.populate_inventory()
        self.inst_progress.config(mode='indeterminate',maximum=100,value=0); self.inst_progress.start(10)
        self.set_status('installed','Scanning plugin folders…')
        threading.Thread(target=self.scan_installed_worker,args=(dirs,),daemon=True).start()
    def scan_installed_worker(self,dirs):
        try:
            inventory=[]
            for d in dirs:
                path=Path(d)
                if not path.exists(): continue
                for item in discover_plugins(path):
                    item['cache_entry']=self.vst_cache.get(Path(item['path']).name.lower(),{})
                    inventory.append(item)
                self.scan_queue.put(('installed_progress',str(path),len(inventory)))
            # De-duplicate exact plugin paths
            seen=set(); unique=[]
            for x in inventory:
                key=x['path'].lower()
                if key not in seen: seen.add(key); unique.append(x)
            # The comparison with project data is done on the UI thread (finish_*_scan),
            # because the project scan may still be filling self.rows at the same time.
            self.scan_queue.put(('installed_done',unique))
        except Exception as e: self.scan_queue.put(('fatal','installed',str(e)))
    def refresh_buttons(self):
        # Each scan only locks the controls that depend on it, so the other one stays usable.
        off=lambda busy:'disabled' if busy else 'normal'
        for b in (self.scan_btn,self.add_project_btn,self.remove_project_btn,self.csv_btn,self.txt_btn): b.config(state=off(self.scanning_projects))
        for b in (self.scan_inst_btn,self.add_plugin_btn,self.remove_plugin_btn,self.inventory_csv_btn): b.config(state=off(self.scanning_installed))
    def set_status(self,part,text):
        # One status line shared by the two scans: "<projects> | <installed>".
        self.status_parts[part]=text
        self.status.set('   |   '.join(t for t in (self.status_parts['projects'],self.status_parts['installed']) if t))
    def inventory_summary(self):
        installed=sum(1 for x in self.inventory if x.get('installed'))
        used=sum(1 for x in self.inventory if x.get('uses',0)>0)
        return f'Inventory: {len(self.inventory)} plugins · {installed} installed · {used} used in projects'

    def finish_error(self,which,message):
        if which=='projects':
            self.scanning_projects=False; self.progress.stop(); self.progress.config(mode='determinate',value=0)
        else:
            self.scanning_installed=False; self.inst_progress.stop(); self.inst_progress.config(mode='determinate',value=0)
        self.refresh_buttons()
        self.set_status(which,f'{which.capitalize()} scan failed')
        messagebox.showerror('Scan failed',message)
    def poll_queue(self):
        try:
            for _ in range(8):
                msg=self.scan_queue.get_nowait(); kind=msg[0]
                if kind=='project_start':
                    total=msg[1]; self.progress.stop(); self.progress.config(mode='determinate',maximum=max(total,1),value=0)
                    self.set_status('projects',f'Found {total} projects — starting scan…')
                elif kind=='project':
                    _,i,total,p,occ,err=msg
                    if err: self.scan_errors.append(f'{p}: {err}')
                    else:
                        self.rows.extend(occ); self.project_files.append(p)
                        for row in occ:
                            key=row.get('plugin_key',row['plugin']); self.plugin_map.setdefault(key,[]).append(row)
                        self.populate_inventory()
                    self.progress.config(value=i); self.set_status('projects',f'Scanning project {i}/{total}: {p.name} · {len(self.plugin_map)} plugin names found')
                elif kind=='project_done':
                    _,total,errors=msg; self.finish_project_scan(total,errors)
                elif kind=='installed_progress':
                    _,path,count=msg; self.set_status('installed',f'Inspecting plugin files: {path} · {count} files discovered so far')
                elif kind=='installed_done':
                    self.installed=msg[1]; self.finish_installed_scan()
                elif kind=='fatal': self.finish_error(msg[1],msg[2])
        except queue.Empty: pass
        self.update_inventory_headings()
        self.root.protocol('WM_DELETE_WINDOW', self.on_close)
        self.root.after(100,self.poll_queue)
    def finish_project_scan(self,total,errors):
        self.scanning_projects=False; self.progress.stop(); self.progress.config(mode='determinate',value=total)
        self.refresh_buttons()
        self.set_status('projects',f'{total} projects scanned · {len(self.plugin_map)} plugin names · {len(self.rows)} instances'+(f' · {len(errors)} errors' if errors else ''))
        if not total: messagebox.showinfo('No projects','No .rpp projects found in that folder.')
        elif errors: messagebox.showwarning('Scan finished with errors','Some files could not be read:\n\n'+'\n'.join(errors[:8]))
        if self.installed_scan_complete:
            compare_installed(self.installed,self.rows)
            self.populate_inventory()
            self.set_status('installed',self.inventory_summary())
    def finish_installed_scan(self):
        self.installed_scan_complete=True
        self.scanning_installed=False; self.inst_progress.stop(); self.inst_progress.config(mode='determinate',value=100); self.refresh_buttons()
        if self.scanning_projects:
            # Matching needs complete project data: finish_project_scan will run the comparison.
            for x in self.installed: x.update(status='Awaiting project scan',matched='',match_type='')
            self.populate_inventory()
            self.set_status('installed',f'Installed scan: {len(self.installed)} entries found · waiting for project scan')
            return
        compare_installed(self.installed,self.rows)
        self.populate_inventory()
        self.set_status('installed',self.inventory_summary())
    def build_inventory(self):
        entries=[]
        claimed=set()
        for key,occurrences in self.plugin_map.items():
            first=occurrences[0]
            libraries={Path(r.get('library','')).name.casefold() for r in occurrences if r.get('library')}
            ids={r.get('plugin_id','') for r in occurrences if r.get('identity_type')=='REAPER VST cache ID' and r.get('plugin_id')}
            names={norm(r.get('plugin','')) for r in occurrences if norm(r.get('plugin',''))}
            match=None
            formats=sorted({project_plugin_format(r.get('format'))
                             for r in occurrences if r.get('format')})
            for item in self.installed:
                path=item.get('path','')
                item_format=item.get('format')
                unknown_dll=(item_format=='Unknown DLL')
                # Never bridge VST2/VST3/CLAP. Unknown DLLs may match VST2
                # only through an exact name after stripping parenthetical metadata.
                if unknown_dll:
                    if 'VST2' not in formats: continue
                elif item_format not in formats:
                    continue
                if item_format not in ('VST2','VST3','CLAP') and not unknown_dll: continue
                if path.casefold() in claimed: continue
                cache_id=item.get('cache_entry',{}).get('numeric_id','') if item_format=='VST2' else ''
                name_match=(norm_base_name(item.get('name','')) in
                            {norm_base_name(r.get('plugin','')) for r in occurrences if norm_base_name(r.get('plugin',''))}
                            if unknown_dll else norm(item.get('name','')) in names)
                if ((not unknown_dll and Path(path).name.casefold() in libraries) or
                    (not unknown_dll and cache_id and cache_id in ids) or name_match):
                    match=item; claimed.add(path.casefold()); break
            display_format=('VST2' if match and match.get('format')=='Unknown DLL'
                            else (match.get('format') if match else ', '.join(formats)))
            if display_format.startswith('VST2 ('):
                display_format='VST2'
            entries.append({'key':key,'name':first.get('plugin',key),'uses':len(occurrences),
                'installed':(bool(match) if self.installed_scan_complete else None),'format':display_format,
                'path':match.get('path','') if match else '', 'occurrences':occurrences})
        for n,item in enumerate(self.installed):
            if item.get('path','').casefold() not in claimed:
                display_format=item.get('format','')
                if display_format.startswith('VST2 ('):
                    display_format='VST2'
                entries.append({'key':'installed:'+str(n)+':'+item.get('path',''),
                    'name':item.get('name','(unnamed plugin)'),'uses':0,'installed':True,
                    'format':display_format,'path':item.get('path',''),'occurrences':[]})
        return entries

    def populate_inventory(self):
        selected=self.plugins.selection()
        selected_key=self.inventory_by_iid.get(selected[0],{}).get('key') if selected else None
        self.inventory=self.build_inventory()
        old_iids=list(self.inventory_by_iid)
        if old_iids: self.plugins.delete(*old_iids)
        self.inventory_by_iid={}
        for n,item in enumerate(self.ordered_inventory()):
            iid='plugin'+str(n); item['_iid']=iid; self.inventory_by_iid[iid]=item
            installed_label='—' if item['installed'] is None else ('Yes' if item['installed'] else 'No')
            self.plugins.insert('','end',iid=iid,text=item['name'],
                values=(item['uses'],installed_label,item['format']))
        self.apply_inventory_sort()
        self.update_inventory_headings()
        if selected_key:
            for iid,item in self.inventory_by_iid.items():
                if item.get('key')==selected_key:
                    self.plugins.selection_set(iid); break

    def select_plugin(self,event=None):
        sel=self.plugins.selection()
        if not sel: return
        item=self.inventory_by_iid.get(sel[0])
        if not item: return
        self.details.delete(*self.details.get_children()); self.details_paths.clear()
        for row in sorted(item.get('occurrences',[]),key=lambda r:(r['project'].casefold(),r['track'])):
            rid=self.details.insert('','end',values=(Path(row['project']).name,row['track'],row['chain'],row['format']))
            self.details_paths[rid]=row['project']
        if item.get('path'):
            label='Not used in scanned projects' if not item.get('occurrences') else 'Installed at'
            rid=self.details.insert('','end',values=(label,item['path'],'Installed plugin',item.get('format','')))
            self.details_paths[rid]=item['path']

    def path_for_plugin_row(self,iid):
        item=self.inventory_by_iid.get(iid)
        return item.get('path','') if item else ''

    def popup_path_menu(self,event,tree,resolver):
        iid=tree.identify_row(event.y)
        if not iid: return
        tree.selection_set(iid)
        self._menu_path=resolver(iid) or ''
        try: self.path_menu.tk_popup(event.x_root,event.y_root)
        finally: self.path_menu.grab_release()
    def open_details_location(self,event):
        iid=self.details.identify_row(event.y)
        if iid: self.open_location(self.details_paths.get(iid,''))
    def open_location(self,path=None):
        path=self._menu_path if path is None else path
        if not path:
            messagebox.showinfo('Location unknown','No file location is known for this item.\nRun "Scan installed plugins" to resolve plugin paths.'); return
        if not reveal_in_file_manager(path):
            messagebox.showwarning('Cannot open location',f'This location no longer exists:\n{path}')
    def copy_path(self):
        if not self._menu_path: return
        self.root.clipboard_clear(); self.root.clipboard_append(self._menu_path)
        self.status.set(f'Path copied: {self._menu_path}')
    def export_csv(self):
        if not self.rows: messagebox.showinfo('Nothing to export','Scan projects first.'); return
        path=filedialog.asksaveasfilename(defaultextension='.csv',filetypes=[('CSV','*.csv')],title='Export plugin usage report')
        if not path: return
        with open(path,'w',newline='',encoding='utf-8-sig') as f:
            w=csv.DictWriter(f,fieldnames=['plugin','plugin_key','plugin_id','identity_type','library','class_uid','format','track','chain','project']); w.writeheader(); w.writerows(self.rows)
        messagebox.showinfo('Export complete',f'CSV saved to:\n{path}')
    def export_inventory_csv(self):
        if not self.inventory:
            messagebox.showinfo('Nothing to export','Scan projects or installed plugins first.'); return
        path=filedialog.asksaveasfilename(defaultextension='.csv',filetypes=[('CSV','*.csv')],title='Export plugin inventory')
        if not path: return
        fields=['name','uses','installed','format','path']
        with open(path,'w',newline='',encoding='utf-8-sig') as f:
            w=csv.DictWriter(f,fieldnames=fields); w.writeheader()
            w.writerows({'name':x['name'],'uses':x['uses'],'installed':('' if x['installed'] is None else ('Yes' if x['installed'] else 'No')),'format':x['format'],'path':x['path']} for x in self.inventory)
        messagebox.showinfo('Export complete',f'CSV saved to:\n{path}')

    def export_txt(self):
        if not self.inventory: messagebox.showinfo('Nothing to export','Scan projects or installed plugins first.'); return
        path=filedialog.asksaveasfilename(defaultextension='.txt',filetypes=[('Text','*.txt')],title='Export plugin list')
        if not path: return
        with open(path,'w',encoding='utf-8') as f:
            f.write('REAPER plugin usage summary\n')
            f.write(f'Projects scanned: {len(self.project_files)}\n\n')
            for item in sorted(self.inventory,key=lambda x:x['name'].casefold()):
                f.write(f"{item['name']} — {item['uses']} use(s) · Installed: {'Unknown' if item['installed'] is None else ('Yes' if item['installed'] else 'No')} · {item['format']}\n")
        messagebox.showinfo('Export complete',f'Text report saved to:\n{path}')

if __name__=='__main__':
    root=tk.Tk(); App(root); root.mainloop(),'',str(s or '')).strip()
    return norm(base)


def project_plugin_format(tag, label='', library=''):
    """Infer the actual plugin format from REAPER's tag and VST header metadata."""
    tag=(tag or '').upper()
    if tag == 'VST':
        # REAPER can serialize VST3 plugins under the generic <VST tag.
        if (label or '').strip().upper().startswith('VST3:'):
            return 'VST3'
        if Path(library or '').suffix.lower() == '.vst3':
            return 'VST3'
        return 'VST2'
    return tag


def compare_installed(installed, project_rows):
    """Compare plugins only within the same format; names never bridge VST2/VST3."""
    rows=list(project_rows)
    for item in installed:
        item_format=(item.get('format') or '').upper()
        # Unknown DLLs cannot be confidently matched to a REAPER plugin entry.
        if item_format not in ('VST2','VST3','CLAP'):
            item['status']='No identity match'; item['matched']=''; item['match_type']='None'
            continue

        # Format filtering must happen before every identity/name fallback.
        compatible_rows=[r for r in rows if project_plugin_format(r.get('format'))==item_format]
        used_libs={Path(r.get('library','')).name.lower() for r in compatible_rows if r.get('library')}
        used_ids={r.get('plugin_id','') for r in compatible_rows
                  if item_format=='VST2' and r.get('identity_type')=='REAPER VST cache ID'}
        used_names=[(r.get('plugin',''),norm(r.get('plugin',''))) for r in compatible_rows]
        lib=Path(item.get('path','')).name.lower()
        cache_entry=item.get('cache_entry',{})
        item_id=cache_entry.get('numeric_id','') if item_format=='VST2' else ''
        name_norm=norm(item.get('name',''))

        # Installed binary basename and VST2 cache ID are strongest where available.
        if lib and lib in used_libs:
            item['status']='Used (library match)'; item['matched']=lib; item['match_type']='Library filename'
        elif item_id and item_id in used_ids:
            item['status']='Used (REAPER ID match)'; item['matched']=item_id; item['match_type']='REAPER VST cache ID'
        elif name_norm and any(name_norm==nn for _,nn in used_names if nn):
            item['status']='Used (exact name match)'; item['matched']=next(n for n,nn in used_names if nn==name_norm); item['match_type']='Name'
        else:
            best_name=''; best_score=0
            for name,nn in used_names:
                score=difflib.SequenceMatcher(None,name_norm,nn).ratio() if name_norm and nn else 0
                if score>best_score: best_score,best_name=score,name
            if best_score>=0.72:
                item['status']='Possible match'; item['matched']=best_name; item['match_type']='Fuzzy name'
            else:
                item['status']='No identity match'; item['matched']=''; item['match_type']='None'
    return installed


class App:
    def __init__(self, root):
        self.root=root; root.title(f'PlugCensus {globals().get("APP_VERSION", "dev")} — REAPER plugin usage & inventory'); set_window_icon(root); root.geometry('1200x760')
        self.settings=load_settings()
        saved_projects=self.settings.get('project_folders')
        if isinstance(saved_projects,list):
            self.project_dirs=[d for d in saved_projects if isinstance(d,str) and d.strip()]
        else:
            legacy=self.settings.get('project_folder','')
            self.project_dirs=[legacy] if isinstance(legacy,str) and legacy.strip() else []
        self.status=tk.StringVar(value='Choose a folder containing REAPER projects (.rpp).')
        self.rows=[]; self.project_files=[]; self.plugin_map={}; self.installed=[]; self.inventory=[]; self.inventory_by_iid={}; self.installed_scan_complete=False; self.scan_queue=queue.Queue(); self.scanning_projects=False; self.scanning_installed=False; self.status_parts={'projects':'','installed':''}; self.vst_cache=load_reaper_vst_cache()
        saved_dirs=self.settings.get('plugin_folders')
        self.plugin_dirs=[d for d in saved_dirs if isinstance(d,str)] if isinstance(saved_dirs,list) else default_plugin_dirs()
        self.inventory_sort_column=self.settings.get('inventory_sort_column','uses')
        if self.inventory_sort_column not in ('name','uses','installed','format'): self.inventory_sort_column='uses'
        self.inventory_sort_reverse=bool(self.settings.get('inventory_sort_reverse',True))
        self.search_var=tk.StringVar(); self._filter_job=None
        mid=ttk.Panedwindow(root,orient='horizontal'); mid.pack(fill='both',expand=True,padx=10,pady=10)
        left=ttk.Frame(mid); right=ttk.Frame(mid); mid.add(left,weight=2); mid.add(right,weight=3)

        project_folders=ttk.LabelFrame(left,text='Project folders',padding=6); project_folders.pack(fill='x',pady=(0,6))
        self.project_list=tk.Listbox(project_folders,height=3,exportselection=False); self.project_list.pack(fill='x')
        for folder in self.project_dirs: self.project_list.insert('end',folder)
        project_buttons=ttk.Frame(project_folders); project_buttons.pack(fill='x',pady=(4,0))
        self.add_project_btn=ttk.Button(project_buttons,text='Add folder…',command=self.add_project_dir); self.add_project_btn.pack(side='left')
        self.remove_project_btn=ttk.Button(project_buttons,text='Remove selected',command=self.remove_project_dir); self.remove_project_btn.pack(side='left',padx=4)
        self.scan_btn=ttk.Button(project_buttons,text='Scan',command=self.scan_projects); self.scan_btn.pack(side='left')

        plugin_folders=ttk.LabelFrame(left,text='Installed plugin folders',padding=6); plugin_folders.pack(fill='x',pady=(0,6))
        self.dir_list=tk.Listbox(plugin_folders,height=3,exportselection=False); self.dir_list.pack(fill='x')
        for folder in self.plugin_dirs: self.dir_list.insert('end',folder)
        dir_buttons=ttk.Frame(plugin_folders); dir_buttons.pack(fill='x',pady=(4,0))
        self.add_plugin_btn=ttk.Button(dir_buttons,text='Add folder…',command=self.add_plugin_dir); self.add_plugin_btn.pack(side='left')
        self.remove_plugin_btn=ttk.Button(dir_buttons,text='Remove selected',command=self.remove_plugin_dir); self.remove_plugin_btn.pack(side='left',padx=4)
        self.scan_inst_btn=ttk.Button(dir_buttons,text='Scan',command=self.scan_installed); self.scan_inst_btn.pack(side='left')
        search=ttk.Frame(left); search.pack(fill='x',pady=(0,4))
        ttk.Label(search,text='Search:').pack(side='left')
        self.search_entry=ttk.Entry(search,textvariable=self.search_var); self.search_entry.pack(side='left',fill='x',expand=True,padx=4)
        ttk.Button(search,text='✕',width=3,command=self.clear_search).pack(side='left')
        self.search_var.trace_add('write',lambda *_:self.schedule_filter())
        self.search_entry.bind('<Escape>',lambda e:self.clear_search())
        root.bind('<Control-f>',self.focus_search)
        ttk.Label(left,text='Plugin inventory (select an entry for details)').pack(anchor='w',pady=(0,4))
        self.plugins=ttk.Treeview(left,columns=('uses','installed','format'),show='tree headings',selectmode='browse')
        self.plugins.heading('#0',text='Plugin',command=lambda:self.sort_inventory('name'))
        self.plugins.heading('uses',text='Uses',command=lambda:self.sort_inventory('uses'))
        self.plugins.heading('installed',text='Installed',command=lambda:self.sort_inventory('installed'))
        self.plugins.heading('format',text='Format',command=lambda:self.sort_inventory('format'))
        self.plugins.column('#0',width=220); self.plugins.column('uses',width=55,anchor='center')
        self.plugins.column('installed',width=70,anchor='center'); self.plugins.column('format',width=100)
        self.plugins.pack(fill='both',expand=True); self.plugins.bind('<<TreeviewSelect>>',self.select_plugin)
        ttk.Label(right,text='Project occurrences / plugin details  (double-click or right-click a row: open location)').pack(anchor='w')
        cols=('project','track','chain','format')
        self.details=ttk.Treeview(right,columns=cols,show='headings')
        for c,title,w in [('project','Project',350),('track','Track',180),('chain','FX chain',110),('format','Format',75)]:
            self.details.heading(c,text=title); self.details.column(c,width=w,anchor='w')
        self.details.pack(fill='both',expand=True)
        self.details_paths={}; self._menu_path=''
        self.path_menu=tk.Menu(root,tearoff=0)
        self.path_menu.add_command(label='Open location…',command=self.open_location)
        self.path_menu.add_command(label='Copy path',command=self.copy_path)
        right_click=['<Button-3>']+(['<Button-2>'] if sys.platform=='darwin' else [])
        for seq in right_click:
            self.details.bind(seq,lambda e:self.popup_path_menu(e,self.details,self.details_paths.get))
            self.plugins.bind(seq,lambda e:self.popup_path_menu(e,self.plugins,self.path_for_plugin_row))
        self.details.bind('<Double-1>',self.open_details_location)
        bottom=ttk.Frame(root,padding=(10,4)); bottom.pack(fill='x')
        self.csv_btn=ttk.Button(bottom,text='Export project report CSV…',command=self.export_csv); self.csv_btn.pack(side='left')
        self.inventory_csv_btn=ttk.Button(bottom,text='Export inventory CSV…',command=self.export_inventory_csv); self.inventory_csv_btn.pack(side='left',padx=6)
        self.txt_btn=ttk.Button(bottom,text='Export plugin list TXT…',command=self.export_txt); self.txt_btn.pack(side='left')
        ttk.Label(bottom,textvariable=self.status).pack(side='left',padx=12)
        bars=ttk.Frame(root); bars.pack(fill='x',padx=10,pady=(0,8))
        ttk.Label(bars,text='Projects').pack(side='left')
        self.progress=ttk.Progressbar(bars,mode='determinate'); self.progress.pack(side='left',fill='x',expand=True,padx=(4,12))
        ttk.Label(bars,text='Installed').pack(side='left')
        self.inst_progress=ttk.Progressbar(bars,mode='determinate'); self.inst_progress.pack(side='left',fill='x',expand=True,padx=(4,0))
        ttk.Label(root,text='Read-only scan. Matches prefer plugin IDs/library names; names are fallback only. No project files are changed.',foreground='#666').pack(anchor='w',padx=10,pady=(0,8))
        self.update_inventory_headings()
        self.root.protocol('WM_DELETE_WINDOW', self.on_close)
        self.root.after(100,self.poll_queue)
    def save_settings(self):
        save_settings({
            'project_folders': list(self.project_dirs),
            'project_folder': self.project_dirs[0] if self.project_dirs else '',
            'plugin_folders': list(self.plugin_dirs),
            'inventory_sort_column': self.inventory_sort_column,
            'inventory_sort_reverse': self.inventory_sort_reverse,
        })
    def sort_inventory(self,column):
        if self.inventory_sort_column==column: self.inventory_sort_reverse=not self.inventory_sort_reverse
        else:
            self.inventory_sort_column=column
            self.inventory_sort_reverse=(column=='uses')
        self.populate_inventory()
        self.save_settings()

    def update_inventory_headings(self):
        labels={'name':'Plugin','uses':'Uses','installed':'Installed','format':'Format'}
        for column,label in labels.items():
            arrow=''
            if self.inventory_sort_column==column: arrow=' ▼' if self.inventory_sort_reverse else ' ▲'
            tree_column='#0' if column=='name' else column
            self.plugins.heading(tree_column,text=label+arrow,command=lambda c=column:self.sort_inventory(c))

    def ordered_inventory(self):
        col=self.inventory_sort_column
        def key(x):
            if col=='name': return x.get('name','').casefold()
            if col=='uses': return x.get('uses',0)
            if col=='installed': return -1 if x.get('installed') is None else int(x.get('installed'))
            return x.get('format','').casefold()
        return sorted(self.inventory,key=key,reverse=self.inventory_sort_reverse)

    def on_close(self):
        self.save_settings()
        self.root.destroy()
    def apply_inventory_sort(self):
        for item in self.ordered_inventory():
            iid=item['_iid']
            if self.plugin_matches(item['name']): self.plugins.move(iid,'','end')
            else: self.plugins.detach(iid)

    def plugin_matches(self,name):
        """Case-insensitive search: every word must appear, or the compact forms must match."""
        q=self.search_var.get().strip().lower()
        if not q: return True
        low=name.lower()
        if all(t in low for t in q.split()): return True
        compact=lambda x:re.sub(r'[^a-z0-9]+','',x)
        cq=compact(q)
        return bool(cq) and cq in compact(low)
    def schedule_filter(self):
        # Small debounce so typing stays smooth with large plugin lists.
        if self._filter_job: self.root.after_cancel(self._filter_job)
        self._filter_job=self.root.after(150,self.apply_filter)
    def apply_filter(self):
        self._filter_job=None
        self.populate_inventory()
    def clear_search(self):
        self.search_var.set(''); self.search_entry.focus_set()
    def focus_search(self,event=None):
        self.search_entry.focus_set(); self.search_entry.select_range(0,'end'); return 'break'
    def add_project_dir(self):
        if self.scanning_projects: return
        initial=self.project_dirs[-1] if self.project_dirs else str(Path.home())
        d=filedialog.askdirectory(title='Add REAPER project folder',initialdir=initial)
        if d:
            normalized=os.path.normcase(os.path.abspath(d))
            if not any(os.path.normcase(os.path.abspath(existing))==normalized for existing in self.project_dirs):
                self.project_dirs.append(d)
                self.project_list.insert('end',d)
                self.save_settings()
    def remove_project_dir(self):
        if self.scanning_projects: return
        selection=self.project_list.curselection()
        if selection:
            index=selection[0]
            self.project_dirs.pop(index)
            self.project_list.delete(index)
            self.save_settings()
    def add_plugin_dir(self):
        initial=self.plugin_dirs[-1] if self.plugin_dirs else str(Path.home())
        d=filedialog.askdirectory(title='Add plugin folder',initialdir=initial)
        if d and d not in self.plugin_dirs:
            self.plugin_dirs.append(d); self.dir_list.insert('end',d)
            self.save_settings()
    def remove_plugin_dir(self):
        sel=self.dir_list.curselection()
        if sel:
            idx=sel[0]; self.plugin_dirs.pop(idx); self.dir_list.delete(idx)
            self.save_settings()
    def scan_projects(self):
        if self.scanning_projects: return
        folders=[Path(folder) for folder in self.project_dirs if Path(folder).is_dir()]
        if not folders:
            messagebox.showerror('Folders required','Add at least one valid project folder first.')
            return
        self.save_settings()  # Remember all configured project folders before scanning.
        self.rows=[]; self.project_files=[]; self.plugin_map={}
        old_iids=list(self.inventory_by_iid)
        if old_iids: self.plugins.delete(*old_iids)
        self.inventory=[]; self.inventory_by_iid.clear()
        self.populate_inventory(); self.details.delete(*self.details.get_children())
        self.scan_errors=[]; self.scanning_projects=True; self.refresh_buttons()
        self.progress.config(mode='indeterminate',maximum=100,value=0); self.progress.start(10)
        self.set_status('projects','Searching for .rpp projects…')
        threading.Thread(target=self.scan_project_worker,args=(folders,),daemon=True).start()
    def scan_project_worker(self,folders):
        try:
            discovered={}
            for folder in folders:
                try:
                    for path in folder.rglob('*'):
                        if path.is_file() and path.suffix.lower()=='.rpp':
                            discovered.setdefault(os.path.normcase(os.path.abspath(path)),path)
                except OSError:
                    continue
            files=sorted(discovered.values(),key=lambda path:str(path).casefold())
            self.scan_queue.put(('project_start',len(files)))
            errors=[]
            for i,p in enumerate(files,1):
                occ,err=parse_project(p,self.vst_cache); self.scan_queue.put(('project',i,len(files),p,occ,err))
                if err: errors.append(f'{p}: {err}')
            self.scan_queue.put(('project_done',len(files),errors))
        except Exception as e: self.scan_queue.put(('fatal','projects',str(e)))
    def scan_installed(self):
        if self.scanning_installed: return
        self.save_settings()  # Persist the configured plugin folders before scanning.
        dirs=list(self.plugin_dirs)
        if not dirs: messagebox.showinfo('Folders required','Add at least one plugin folder.'); return
        self.scanning_installed=True; self.refresh_buttons()
        self.installed=[]; self.installed_scan_complete=False; self.details.delete(*self.details.get_children()); self.populate_inventory()
        self.inst_progress.config(mode='indeterminate',maximum=100,value=0); self.inst_progress.start(10)
        self.set_status('installed','Scanning plugin folders…')
        threading.Thread(target=self.scan_installed_worker,args=(dirs,),daemon=True).start()
    def scan_installed_worker(self,dirs):
        try:
            inventory=[]
            for d in dirs:
                path=Path(d)
                if not path.exists(): continue
                for item in discover_plugins(path):
                    item['cache_entry']=self.vst_cache.get(Path(item['path']).name.lower(),{})
                    inventory.append(item)
                self.scan_queue.put(('installed_progress',str(path),len(inventory)))
            # De-duplicate exact plugin paths
            seen=set(); unique=[]
            for x in inventory:
                key=x['path'].lower()
                if key not in seen: seen.add(key); unique.append(x)
            # The comparison with project data is done on the UI thread (finish_*_scan),
            # because the project scan may still be filling self.rows at the same time.
            self.scan_queue.put(('installed_done',unique))
        except Exception as e: self.scan_queue.put(('fatal','installed',str(e)))
    def refresh_buttons(self):
        # Each scan only locks the controls that depend on it, so the other one stays usable.
        off=lambda busy:'disabled' if busy else 'normal'
        for b in (self.scan_btn,self.add_project_btn,self.remove_project_btn,self.csv_btn,self.txt_btn): b.config(state=off(self.scanning_projects))
        for b in (self.scan_inst_btn,self.add_plugin_btn,self.remove_plugin_btn,self.inventory_csv_btn): b.config(state=off(self.scanning_installed))
    def set_status(self,part,text):
        # One status line shared by the two scans: "<projects> | <installed>".
        self.status_parts[part]=text
        self.status.set('   |   '.join(t for t in (self.status_parts['projects'],self.status_parts['installed']) if t))
    def inventory_summary(self):
        installed=sum(1 for x in self.inventory if x.get('installed'))
        used=sum(1 for x in self.inventory if x.get('uses',0)>0)
        return f'Inventory: {len(self.inventory)} plugins · {installed} installed · {used} used in projects'

    def finish_error(self,which,message):
        if which=='projects':
            self.scanning_projects=False; self.progress.stop(); self.progress.config(mode='determinate',value=0)
        else:
            self.scanning_installed=False; self.inst_progress.stop(); self.inst_progress.config(mode='determinate',value=0)
        self.refresh_buttons()
        self.set_status(which,f'{which.capitalize()} scan failed')
        messagebox.showerror('Scan failed',message)
    def poll_queue(self):
        try:
            for _ in range(8):
                msg=self.scan_queue.get_nowait(); kind=msg[0]
                if kind=='project_start':
                    total=msg[1]; self.progress.stop(); self.progress.config(mode='determinate',maximum=max(total,1),value=0)
                    self.set_status('projects',f'Found {total} projects — starting scan…')
                elif kind=='project':
                    _,i,total,p,occ,err=msg
                    if err: self.scan_errors.append(f'{p}: {err}')
                    else:
                        self.rows.extend(occ); self.project_files.append(p)
                        for row in occ:
                            key=row.get('plugin_key',row['plugin']); self.plugin_map.setdefault(key,[]).append(row)
                        self.populate_inventory()
                    self.progress.config(value=i); self.set_status('projects',f'Scanning project {i}/{total}: {p.name} · {len(self.plugin_map)} plugin names found')
                elif kind=='project_done':
                    _,total,errors=msg; self.finish_project_scan(total,errors)
                elif kind=='installed_progress':
                    _,path,count=msg; self.set_status('installed',f'Inspecting plugin files: {path} · {count} files discovered so far')
                elif kind=='installed_done':
                    self.installed=msg[1]; self.finish_installed_scan()
                elif kind=='fatal': self.finish_error(msg[1],msg[2])
        except queue.Empty: pass
        self.update_inventory_headings()
        self.root.protocol('WM_DELETE_WINDOW', self.on_close)
        self.root.after(100,self.poll_queue)
    def finish_project_scan(self,total,errors):
        self.scanning_projects=False; self.progress.stop(); self.progress.config(mode='determinate',value=total)
        self.refresh_buttons()
        self.set_status('projects',f'{total} projects scanned · {len(self.plugin_map)} plugin names · {len(self.rows)} instances'+(f' · {len(errors)} errors' if errors else ''))
        if not total: messagebox.showinfo('No projects','No .rpp projects found in that folder.')
        elif errors: messagebox.showwarning('Scan finished with errors','Some files could not be read:\n\n'+'\n'.join(errors[:8]))
        if self.installed_scan_complete:
            compare_installed(self.installed,self.rows)
            self.populate_inventory()
            self.set_status('installed',self.inventory_summary())
    def finish_installed_scan(self):
        self.installed_scan_complete=True
        self.scanning_installed=False; self.inst_progress.stop(); self.inst_progress.config(mode='determinate',value=100); self.refresh_buttons()
        if self.scanning_projects:
            # Matching needs complete project data: finish_project_scan will run the comparison.
            for x in self.installed: x.update(status='Awaiting project scan',matched='',match_type='')
            self.populate_inventory()
            self.set_status('installed',f'Installed scan: {len(self.installed)} entries found · waiting for project scan')
            return
        compare_installed(self.installed,self.rows)
        self.populate_inventory()
        self.set_status('installed',self.inventory_summary())
    def build_inventory(self):
        entries=[]
        claimed=set()
        for key,occurrences in self.plugin_map.items():
            first=occurrences[0]
            libraries={Path(r.get('library','')).name.casefold() for r in occurrences if r.get('library')}
            ids={r.get('plugin_id','') for r in occurrences if r.get('identity_type')=='REAPER VST cache ID' and r.get('plugin_id')}
            names={norm(r.get('plugin','')) for r in occurrences if norm(r.get('plugin',''))}
            match=None
            formats=sorted({project_plugin_format(r.get('format'))
                             for r in occurrences if r.get('format')})
            for item in self.installed:
                path=item.get('path','')
                # Never merge a VST2 project occurrence with a same-named VST3 (or vice versa).
                if item.get('format') not in formats: continue
                if item.get('format') not in ('VST2','VST3','CLAP'): continue
                if path.casefold() in claimed: continue
                cache_id=item.get('cache_entry',{}).get('numeric_id','') if item.get('format')=='VST2' else ''
                if (Path(path).name.casefold() in libraries or (cache_id and cache_id in ids) or
                    (norm(item.get('name','')) in names)):
                    match=item; claimed.add(path.casefold()); break
            display_format=match.get('format') if match else ', '.join(formats)
            if display_format.startswith('VST2 ('):
                display_format='VST2'
            entries.append({'key':key,'name':first.get('plugin',key),'uses':len(occurrences),
                'installed':(bool(match) if self.installed_scan_complete else None),'format':display_format,
                'path':match.get('path','') if match else '', 'occurrences':occurrences})
        for n,item in enumerate(self.installed):
            if item.get('path','').casefold() not in claimed:
                display_format=item.get('format','')
                if display_format.startswith('VST2 ('):
                    display_format='VST2'
                entries.append({'key':'installed:'+str(n)+':'+item.get('path',''),
                    'name':item.get('name','(unnamed plugin)'),'uses':0,'installed':True,
                    'format':display_format,'path':item.get('path',''),'occurrences':[]})
        return entries

    def populate_inventory(self):
        selected=self.plugins.selection()
        selected_key=self.inventory_by_iid.get(selected[0],{}).get('key') if selected else None
        self.inventory=self.build_inventory()
        old_iids=list(self.inventory_by_iid)
        if old_iids: self.plugins.delete(*old_iids)
        self.inventory_by_iid={}
        for n,item in enumerate(self.ordered_inventory()):
            iid='plugin'+str(n); item['_iid']=iid; self.inventory_by_iid[iid]=item
            installed_label='—' if item['installed'] is None else ('Yes' if item['installed'] else 'No')
            self.plugins.insert('','end',iid=iid,text=item['name'],
                values=(item['uses'],installed_label,item['format']))
        self.apply_inventory_sort()
        self.update_inventory_headings()
        if selected_key:
            for iid,item in self.inventory_by_iid.items():
                if item.get('key')==selected_key:
                    self.plugins.selection_set(iid); break

    def select_plugin(self,event=None):
        sel=self.plugins.selection()
        if not sel: return
        item=self.inventory_by_iid.get(sel[0])
        if not item: return
        self.details.delete(*self.details.get_children()); self.details_paths.clear()
        for row in sorted(item.get('occurrences',[]),key=lambda r:(r['project'].casefold(),r['track'])):
            rid=self.details.insert('','end',values=(Path(row['project']).name,row['track'],row['chain'],row['format']))
            self.details_paths[rid]=row['project']
        if item.get('path'):
            label='Not used in scanned projects' if not item.get('occurrences') else 'Installed at'
            rid=self.details.insert('','end',values=(label,item['path'],'Installed plugin',item.get('format','')))
            self.details_paths[rid]=item['path']

    def path_for_plugin_row(self,iid):
        item=self.inventory_by_iid.get(iid)
        return item.get('path','') if item else ''

    def popup_path_menu(self,event,tree,resolver):
        iid=tree.identify_row(event.y)
        if not iid: return
        tree.selection_set(iid)
        self._menu_path=resolver(iid) or ''
        try: self.path_menu.tk_popup(event.x_root,event.y_root)
        finally: self.path_menu.grab_release()
    def open_details_location(self,event):
        iid=self.details.identify_row(event.y)
        if iid: self.open_location(self.details_paths.get(iid,''))
    def open_location(self,path=None):
        path=self._menu_path if path is None else path
        if not path:
            messagebox.showinfo('Location unknown','No file location is known for this item.\nRun "Scan installed plugins" to resolve plugin paths.'); return
        if not reveal_in_file_manager(path):
            messagebox.showwarning('Cannot open location',f'This location no longer exists:\n{path}')
    def copy_path(self):
        if not self._menu_path: return
        self.root.clipboard_clear(); self.root.clipboard_append(self._menu_path)
        self.status.set(f'Path copied: {self._menu_path}')
    def export_csv(self):
        if not self.rows: messagebox.showinfo('Nothing to export','Scan projects first.'); return
        path=filedialog.asksaveasfilename(defaultextension='.csv',filetypes=[('CSV','*.csv')],title='Export plugin usage report')
        if not path: return
        with open(path,'w',newline='',encoding='utf-8-sig') as f:
            w=csv.DictWriter(f,fieldnames=['plugin','plugin_key','plugin_id','identity_type','library','class_uid','format','track','chain','project']); w.writeheader(); w.writerows(self.rows)
        messagebox.showinfo('Export complete',f'CSV saved to:\n{path}')
    def export_inventory_csv(self):
        if not self.inventory:
            messagebox.showinfo('Nothing to export','Scan projects or installed plugins first.'); return
        path=filedialog.asksaveasfilename(defaultextension='.csv',filetypes=[('CSV','*.csv')],title='Export plugin inventory')
        if not path: return
        fields=['name','uses','installed','format','path']
        with open(path,'w',newline='',encoding='utf-8-sig') as f:
            w=csv.DictWriter(f,fieldnames=fields); w.writeheader()
            w.writerows({'name':x['name'],'uses':x['uses'],'installed':('' if x['installed'] is None else ('Yes' if x['installed'] else 'No')),'format':x['format'],'path':x['path']} for x in self.inventory)
        messagebox.showinfo('Export complete',f'CSV saved to:\n{path}')

    def export_txt(self):
        if not self.inventory: messagebox.showinfo('Nothing to export','Scan projects or installed plugins first.'); return
        path=filedialog.asksaveasfilename(defaultextension='.txt',filetypes=[('Text','*.txt')],title='Export plugin list')
        if not path: return
        with open(path,'w',encoding='utf-8') as f:
            f.write('REAPER plugin usage summary\n')
            f.write(f'Projects scanned: {len(self.project_files)}\n\n')
            for item in sorted(self.inventory,key=lambda x:x['name'].casefold()):
                f.write(f"{item['name']} — {item['uses']} use(s) · Installed: {'Unknown' if item['installed'] is None else ('Yes' if item['installed'] else 'No')} · {item['format']}\n")
        messagebox.showinfo('Export complete',f'Text report saved to:\n{path}')

if __name__=='__main__':
    root=tk.Tk(); App(root); root.mainloop()
