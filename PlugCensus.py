#!/usr/bin/env python3
"""PlugCensus — read-only REAPER project and installed plugin inventory scanner. Standard library only."""
from pathlib import Path
import re, csv, tkinter as tk, threading, queue, difflib, os, json, sys, subprocess
from tkinter import ttk, filedialog, messagebox

PLUGIN_TAGS = {'VST','VST3','CLAP','JS','AU','DX','LV2','ARA','VIDEO_EFFECT'}
PLUGIN_RE = re.compile(r'^\s*<(' + '|'.join(sorted(PLUGIN_TAGS)) + r')\s+(?:"([^"]+)"|([^\s>]+))', re.I)
NAME_RE = re.compile(r'^\s*NAME\s+(?:"([^"]+)"|(.+?))\s*$', re.I)
PLUGIN_EXTS = {'.dll', '.clap'}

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
            lib_key=Path(library).name.lower() if library else ''
            cache_entry=vst_cache.get(lib_key,{})
            # Stable keys prefer VST3 class IDs, then REAPER's VST2 numeric IDs
            # from its cache, then a library filename, then a normalized name.
            if class_uid:
                plugin_key=f'VST3_UID:{class_uid}'
                identity_type='VST3 class UID'
                identity_value=class_uid
            elif tag in ('VST','VST3') and cache_entry.get('numeric_id'):
                plugin_key=f'VST_CACHE_ID:{cache_entry["numeric_id"]}:{lib_key}'
                identity_type='REAPER VST cache ID'
                identity_value=cache_entry['numeric_id']
            elif library:
                plugin_key=f'{tag}_LIB:{lib_key}'
                identity_type='Library filename'
                identity_value=library
            else:
                plugin_key=f'{tag}_NAME:{norm(plugin)}'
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
                'format':tag,'track':owner,'chain':chain,'project':str(path)})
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


def discover_plugins(folder):
    """Returns a deduplicated inventory. DLLs are heuristically treated as VST2 files."""
    found=[]
    try:
        for p in Path(folder).rglob('*'):
            if p.is_dir() and p.suffix.lower()=='.vst3':
                found.append({'name':p.stem,'format':'VST3','path':str(p)}); continue
            if p.is_file() and p.suffix.lower() in PLUGIN_EXTS:
                ext=p.suffix.lower()
                fmt='CLAP' if ext=='.clap' else 'VST2 (DLL; may include non-plugin DLLs)'
                found.append({'name':p.stem,'format':fmt,'path':str(p)})
    except Exception:
        pass
    return found


def norm(s):
    s=s.lower()
    s=re.sub(r'\b(vst|vst2|vst3|clap|plugin|plug-in|audio|fx)\b',' ',s)
    return re.sub(r'[^a-z0-9]+','',s)


def compare_installed(installed, project_rows):
    """Conservative comparison: binary/library identity first, names as a fallback."""
    rows=list(project_rows)
    used_libs={Path(r.get('library','')).name.lower() for r in rows if r.get('library')}
    used_ids={r.get('plugin_id','') for r in rows if r.get('identity_type')=='REAPER VST cache ID'}
    used_uids={r.get('class_uid','').upper() for r in rows if r.get('class_uid')}
    used_names=[(r.get('plugin',''),norm(r.get('plugin',''))) for r in rows]
    for item in installed:
        lib=Path(item.get('path','')).name.lower()
        cache_entry=item.get('cache_entry',{})
        item_id=cache_entry.get('numeric_id','')
        name_norm=norm(item['name'])
        # Installed binary basename and cached numeric ID are strongest where available.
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
        self.root=root; root.title('PlugCensus — REAPER plugin usage & inventory'); set_window_icon(root); root.geometry('1200x760')
        self.settings=load_settings()
        self.root_dir=tk.StringVar(value=self.settings.get('project_folder',''))
        self.status=tk.StringVar(value='Choose a folder containing REAPER projects (.rpp).')
        self.rows=[]; self.project_files=[]; self.plugin_map={}; self.installed=[]; self.scan_queue=queue.Queue(); self.scanning_projects=False; self.scanning_installed=False; self.status_parts={'projects':'','installed':''}; self.vst_cache=load_reaper_vst_cache()
        self.sort_column='count'; self.sort_reverse=True
        saved_dirs=self.settings.get('plugin_folders')
        self.plugin_dirs=[d for d in saved_dirs if isinstance(d,str)] if isinstance(saved_dirs,list) else default_plugin_dirs()
        self.sort_column=self.settings.get('sort_column','count') if self.settings.get('sort_column') in ('count','name') else 'count'
        self.sort_reverse=bool(self.settings.get('sort_reverse',self.sort_column=='count'))
        self.installed_sort_column=self.settings.get('installed_sort_column','name') if self.settings.get('installed_sort_column') in ('name','uses','status','format') else 'name'
        self.installed_sort_reverse=bool(self.settings.get('installed_sort_reverse',False))
        self.search_var=tk.StringVar(); self._plugins_hidden=set(); self._filter_job=None
        top=ttk.Frame(root,padding=10); top.pack(fill='x')
        ttk.Label(top,text='Project folder:').pack(side='left')
        ttk.Entry(top,textvariable=self.root_dir).pack(side='left',fill='x',expand=True,padx=6)
        self.browse_btn=ttk.Button(top,text='Browse…',command=self.browse); self.browse_btn.pack(side='left')
        self.scan_btn=ttk.Button(top,text='Scan projects',command=self.scan_projects); self.scan_btn.pack(side='left',padx=(6,0))
        self.scan_inst_btn=ttk.Button(top,text='Scan installed plugins',command=self.scan_installed); self.scan_inst_btn.pack(side='left',padx=(6,0))
        mid=ttk.Panedwindow(root,orient='horizontal'); mid.pack(fill='both',expand=True,padx=10,pady=4)
        left=ttk.Frame(mid); right=ttk.Frame(mid); mid.add(left,weight=1); mid.add(right,weight=3)
        search=ttk.Frame(left); search.pack(fill='x',pady=(0,4))
        ttk.Label(search,text='Search:').pack(side='left')
        self.search_entry=ttk.Entry(search,textvariable=self.search_var); self.search_entry.pack(side='left',fill='x',expand=True,padx=4)
        ttk.Button(search,text='✕',width=3,command=self.clear_search).pack(side='left')
        self.search_var.trace_add('write',lambda *_:self.schedule_filter())
        self.search_entry.bind('<Escape>',lambda e:self.clear_search())
        root.bind('<Control-f>',self.focus_search)
        self.tabs=ttk.Notebook(left); self.tabs.pack(fill='both',expand=True)
        used_tab=ttk.Frame(self.tabs); installed_tab=ttk.Frame(self.tabs)
        self.tabs.add(used_tab,text='Used in projects'); self.tabs.add(installed_tab,text='Installed')
        ttk.Label(used_tab,text='Project plugins (click for details)').pack(anchor='w')
        self.plugins=ttk.Treeview(used_tab,columns=('count',),show='tree headings',selectmode='browse')
        self.plugins.heading('#0',text='Plugin',command=lambda:self.sort_plugins('name')); self.plugins.heading('count',text='Uses',command=lambda:self.sort_plugins('count'))
        self.plugins.column('#0',width=270); self.plugins.column('count',width=60,anchor='center')
        self.plugins.pack(fill='both',expand=True); self.plugins.bind('<<TreeviewSelect>>',self.select_used_plugin)
        inst_top=ttk.Frame(installed_tab); inst_top.pack(fill='x')
        ttk.Label(inst_top,text='Installed plugin folders (add custom locations)').pack(anchor='w')
        self.dir_list=tk.Listbox(installed_tab,height=5); self.dir_list.pack(fill='x',expand=False,pady=3)
        for folder in self.plugin_dirs: self.dir_list.insert('end',folder)
        dir_buttons=ttk.Frame(installed_tab); dir_buttons.pack(fill='x')
        ttk.Button(dir_buttons,text='Add folder…',command=self.add_plugin_dir).pack(side='left')
        ttk.Button(dir_buttons,text='Remove selected',command=self.remove_plugin_dir).pack(side='left',padx=4)
        ttk.Label(installed_tab,text='Inventory (select for path details)').pack(anchor='w',pady=(6,0))
        self.inst_tree=ttk.Treeview(installed_tab,columns=('uses','status','format'),show='tree headings',selectmode='browse')
        self.inst_tree.heading('#0',text='Plugin / file',command=lambda:self.sort_installed('name')); self.inst_tree.heading('uses',text='Uses',command=lambda:self.sort_installed('uses')); self.inst_tree.heading('status',text='Status',command=lambda:self.sort_installed('status')); self.inst_tree.heading('format',text='Format',command=lambda:self.sort_installed('format'))
        self.inst_tree.column('#0',width=200); self.inst_tree.column('uses',width=55,anchor='center'); self.inst_tree.column('status',width=125); self.inst_tree.column('format',width=125)
        self.inst_tree.pack(fill='both',expand=True); self.inst_tree.bind('<<TreeviewSelect>>',self.select_installed_plugin)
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
            self.inst_tree.bind(seq,lambda e:self.popup_path_menu(e,self.inst_tree,self.path_for_installed_row))
            self.plugins.bind(seq,lambda e:self.popup_path_menu(e,self.plugins,self.path_for_used_row))
        self.details.bind('<Double-1>',self.open_details_location)
        bottom=ttk.Frame(root,padding=(10,4)); bottom.pack(fill='x')
        self.csv_btn=ttk.Button(bottom,text='Export project report CSV…',command=self.export_csv); self.csv_btn.pack(side='left')
        self.inst_csv_btn=ttk.Button(bottom,text='Export installed inventory CSV…',command=self.export_installed_csv); self.inst_csv_btn.pack(side='left',padx=6)
        self.txt_btn=ttk.Button(bottom,text='Export plugin list TXT…',command=self.export_txt); self.txt_btn.pack(side='left')
        ttk.Label(bottom,textvariable=self.status).pack(side='left',padx=12)
        bars=ttk.Frame(root); bars.pack(fill='x',padx=10,pady=(0,8))
        ttk.Label(bars,text='Projects').pack(side='left')
        self.progress=ttk.Progressbar(bars,mode='determinate'); self.progress.pack(side='left',fill='x',expand=True,padx=(4,12))
        ttk.Label(bars,text='Installed').pack(side='left')
        self.inst_progress=ttk.Progressbar(bars,mode='determinate'); self.inst_progress.pack(side='left',fill='x',expand=True,padx=(4,0))
        ttk.Label(root,text='Read-only scan. Matches prefer plugin IDs/library names; names are fallback only. No project files are changed.',foreground='#666').pack(anchor='w',padx=10,pady=(0,8))
        self.update_sort_headings()
        self.root.protocol('WM_DELETE_WINDOW', self.on_close)
        self.root.after(100,self.poll_queue)
    def save_settings(self):
        save_settings({
            'project_folder': self.root_dir.get().strip(),
            'plugin_folders': list(self.plugin_dirs),
            'sort_column': self.sort_column,
            'sort_reverse': self.sort_reverse,
            'installed_sort_column': self.installed_sort_column,
            'installed_sort_reverse': self.installed_sort_reverse,
        })
    def sort_installed(self, column):
        # Clicking the active heading reverses its order; a new column starts ascending.
        if self.installed_sort_column == column:
            self.installed_sort_reverse = not self.installed_sort_reverse
        else:
            self.installed_sort_column = column
            self.installed_sort_reverse = False
        self.populate_installed()
        self.update_installed_sort_headings()
        self.save_settings()

    def update_installed_sort_headings(self):
        labels = {'name': 'Plugin / file', 'uses': 'Uses', 'status': 'Status', 'format': 'Format'}
        for column, label in labels.items():
            arrow = ''
            if self.installed_sort_column == column:
                arrow = ' ▼' if self.installed_sort_reverse else ' ▲'
            tree_column = '#0' if column == 'name' else column
            self.inst_tree.heading(tree_column, text=label + arrow,
                                   command=lambda c=column: self.sort_installed(c))

    def installed_sort_key(self, item, column):
        if column == 'name':
            return item.get('name', '').casefold()
        if column == 'status':
            return item.get('status', '').casefold()
        if column == 'format':
            return item.get('format', '').casefold()
        uses = self.installed_usage_count(item)
        # Keep unknown counts ('?' / '…') after numeric counts in either direction.
        try:
            return (0, int(uses))
        except (ValueError, TypeError):
            return (1, str(uses))

    def ordered_installed(self):
        column = self.installed_sort_column
        items = list(self.installed)
        if column == 'uses':
            known = [x for x in items if isinstance(self.installed_sort_key(x, column)[1], int)]
            unknown = [x for x in items if x not in known]
            known.sort(key=lambda x: self.installed_sort_key(x, column)[1],
                       reverse=self.installed_sort_reverse)
            unknown.sort(key=lambda x: x.get('name', '').casefold())
            return known + unknown
        return sorted(items, key=lambda x: self.installed_sort_key(x, column),
                      reverse=self.installed_sort_reverse)

    def on_close(self):
        self.save_settings()
        self.root.destroy()
    def sort_plugins(self, column):
        # Clicking the same heading toggles direction; a new heading starts ascending.
        if self.sort_column == column:
            self.sort_reverse = not self.sort_reverse
        else:
            self.sort_column = column
            self.sort_reverse = (column == 'count')  # usage: highest first by default
        self.apply_plugin_sort()
        self.update_sort_headings()
        self.save_settings()
    def apply_plugin_sort(self):
        # Include items currently hidden by the search filter so they can reappear.
        children=list(self.plugins.get_children(''))+list(self._plugins_hidden)
        def name_key(iid):
            return self.plugins.item(iid,'text').lower()
        def count_key(iid):
            values=self.plugins.item(iid,'values')
            try: return int(values[0])
            except (ValueError,TypeError,IndexError): return -1
        # Stable tie-break: alphabetical order for equal usage counts.
        if self.sort_column == 'count':
            ordered=sorted(children,key=name_key)
            ordered=sorted(ordered,key=count_key,reverse=self.sort_reverse)
        else:
            ordered=sorted(children,key=name_key,reverse=self.sort_reverse)
        for iid in ordered:
            if self.plugin_matches(self.plugins.item(iid,'text')):
                self.plugins.move(iid,'', 'end'); self._plugins_hidden.discard(iid)
            else:
                self.plugins.detach(iid); self._plugins_hidden.add(iid)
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
        self.apply_plugin_sort()
        if self.installed: self.populate_installed()
    def clear_search(self):
        self.search_var.set(''); self.search_entry.focus_set()
    def focus_search(self,event=None):
        self.search_entry.focus_set(); self.search_entry.select_range(0,'end'); return 'break'
    def update_sort_headings(self):
        name_label='Plugin' + (' ▲' if self.sort_column=='name' and not self.sort_reverse else ' ▼' if self.sort_column=='name' else '')
        count_label='Uses' + (' ▲' if self.sort_column=='count' and not self.sort_reverse else ' ▼' if self.sort_column=='count' else '')
        self.plugins.heading('#0',text=name_label,command=lambda:self.sort_plugins('name'))
        self.plugins.heading('count',text=count_label,command=lambda:self.sort_plugins('count'))
    def browse(self):
        if self.scanning_projects: return
        initial=self.root_dir.get().strip() or str(Path.home())
        d=filedialog.askdirectory(title='Choose REAPER project folder',initialdir=initial)
        if d:
            self.root_dir.set(d)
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
        d=Path(self.root_dir.get().strip())
        if not d.is_dir(): messagebox.showerror('Folder required','Choose a valid project folder first.'); return
        self.save_settings()  # Remember this folder as soon as the user starts a scan.
        self.rows=[]; self.project_files=[]; self.plugin_map={}
        self.plugins.delete(*self.plugins.get_children(),*self._plugins_hidden); self._plugins_hidden.clear()
        self.details.delete(*self.details.get_children())
        self.scan_errors=[]; self.scanning_projects=True; self.refresh_buttons()
        self.progress.config(mode='indeterminate',maximum=100,value=0); self.progress.start(10)
        self.set_status('projects','Searching for .rpp projects…')
        threading.Thread(target=self.scan_project_worker,args=(d,),daemon=True).start()
    def scan_project_worker(self,folder):
        try:
            files=sorted(p for p in folder.rglob('*') if p.is_file() and p.suffix.lower()=='.rpp')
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
        self.installed=[]; self.drop_zero_candidates()
        self.inst_tree.delete(*self.inst_tree.get_children()); self.details.delete(*self.details.get_children())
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
        for b in (self.scan_btn,self.browse_btn,self.csv_btn,self.txt_btn): b.config(state=off(self.scanning_projects))
        for b in (self.scan_inst_btn,self.inst_csv_btn): b.config(state=off(self.scanning_installed))
    def set_status(self,part,text):
        # One status line shared by the two scans: "<projects> | <installed>".
        self.status_parts[part]=text
        self.status.set('   |   '.join(t for t in (self.status_parts['projects'],self.status_parts['installed']) if t))
    def installed_summary(self):
        used=sum(1 for x in self.installed if x['status'].startswith('Used'))
        possible=sum(1 for x in self.installed if x['status'].startswith('Possible'))
        unmatched=sum(1 for x in self.installed if x['status']=='No identity match')
        return f'Installed: {len(self.installed)} entries · {used} matched · {possible} possible · {unmatched} unmatched'
    def drop_zero_candidates(self,keep=()):
        for iid in [*self.plugins.get_children(''),*self._plugins_hidden]:
            if iid.startswith('zero::') and iid not in keep:
                self.plugins.delete(iid); self._plugins_hidden.discard(iid)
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
                            key=row.get('plugin_key',row['plugin']); current=self.plugin_map.setdefault(key,[]); current.append(row); count=len(current)
                            display=row['plugin']
                            if self.plugins.exists(key): self.plugins.item(key,text=display,values=(count,))
                            else: self.plugins.insert('', 'end',iid=key,text=display,values=(count,))
                        self.apply_plugin_sort()
                    self.progress.config(value=i); self.set_status('projects',f'Scanning project {i}/{total}: {p.name} · {len(self.plugin_map)} plugin names found')
                elif kind=='project_done':
                    _,total,errors=msg; self.finish_project_scan(total,errors)
                elif kind=='installed_progress':
                    _,path,count=msg; self.set_status('installed',f'Inspecting plugin files: {path} · {count} files discovered so far')
                elif kind=='installed_done':
                    self.installed=msg[1]; self.finish_installed_scan()
                elif kind=='fatal': self.finish_error(msg[1],msg[2])
        except queue.Empty: pass
        self.update_sort_headings()
        self.root.protocol('WM_DELETE_WINDOW', self.on_close)
        self.root.after(100,self.poll_queue)
    def finish_project_scan(self,total,errors):
        self.scanning_projects=False; self.progress.stop(); self.progress.config(mode='determinate',value=total)
        self.refresh_buttons()
        self.set_status('projects',f'{total} projects scanned · {len(self.plugin_map)} plugin names · {len(self.rows)} instances'+(f' · {len(errors)} errors' if errors else ''))
        if not total: messagebox.showinfo('No projects','No .rpp projects found in that folder.')
        elif errors: messagebox.showwarning('Scan finished with errors','Some files could not be read:\n\n'+'\n'.join(errors[:8]))
        if self.installed:
            compare_installed(self.installed,self.rows)
            self.populate_installed()
            self.populate_project_plugin_list()
            self.set_status('installed',self.installed_summary())
    def finish_installed_scan(self):
        self.scanning_installed=False; self.inst_progress.stop(); self.inst_progress.config(mode='determinate',value=100); self.refresh_buttons()
        if self.scanning_projects:
            # Matching needs complete project data: finish_project_scan will run the comparison.
            for x in self.installed: x.update(status='Awaiting project scan',matched='',match_type='')
            self.populate_installed()
            self.set_status('installed',f'Installed: {len(self.installed)} entries found · comparison runs when the project scan ends')
            return
        compare_installed(self.installed,self.rows)
        self.populate_installed()
        self.populate_project_plugin_list()
        self.set_status('installed',self.installed_summary())
    def populate_installed(self):
        self.inst_tree.delete(*self.inst_tree.get_children())
        for i,item in enumerate(self.ordered_installed()):
            iid=f'inst{i}'; item['_iid']=iid
            if not self.plugin_matches(item['name']): continue
            uses = self.installed_usage_count(item)
            # Possible matches are deliberately not counted as zero: they need manual review.
            if item['status'].startswith('Possible match'):
                uses='?'
            elif item['status'].startswith('Awaiting'):
                uses='…'
            self.inst_tree.insert('', 'end',iid=iid,text=item['name'],values=(uses,item['status'],item['format']))
        self.update_installed_sort_headings()

    def installed_usage_count(self,item):
        if item.get('status','').startswith('Possible match'):
            return '?'
        if item.get('status','').startswith('No identity match'):
            return 0
        matched=item.get('matched','')
        return sum(1 for row in self.rows if matched and (matched in (Path(row.get('library','')).name.lower(),row.get('plugin_id',''),row.get('plugin','')) or row.get('plugin_key')==matched))

    def populate_project_plugin_list(self):
        # Keep project plugins grouped by stable identity keys, not display names.
        for key, occurrences in self.plugin_map.items():
            display=occurrences[0]['plugin']
            if self.plugins.exists(key):
                self.plugins.item(key,text=display,values=(len(occurrences),))
            else:
                self.plugins.insert('', 'end',iid=key,text=display,values=(len(occurrences),))
        # Add confidently unmatched installed entries as zero-use candidates (and drop stale ones).
        self.drop_zero_candidates(keep={f'zero::{x["path"]}' for x in self.installed if x.get('status')=='No identity match'})
        for item in self.installed:
            if item.get('status') == 'No identity match':
                display_name=item['name']
                iid=f'zero::{item["path"]}'
                if not self.plugins.exists(iid):
                    self.plugins.insert('', 'end',iid=iid,text=display_name,values=(0,))
        self.apply_plugin_sort()
        self.update_sort_headings()
    def select_used_plugin(self,event=None):
        sel=self.plugins.selection()
        if not sel: return
        iid=sel[0]; self.details.delete(*self.details.get_children()); self.details_paths.clear()
        if iid.startswith('zero::'):
            item=next((x for x in self.installed if f'zero::{x["path"]}'==iid),None)
            if item:
                rid=self.details.insert('', 'end',values=('No identity match found',item['path'],'Unused candidate',item['format']))
                self.details_paths[rid]=item['path']
            return
        key=iid
        for row in sorted(self.plugin_map.get(key,[]),key=lambda r:(r['project'].lower(),r['track'])):
            rid=self.details.insert('', 'end',values=(Path(row['project']).name,row['track'],row['chain'],row['format']+' · '+row.get('identity_type','')+' '+row.get('plugin_id','')))
            self.details_paths[rid]=row['project']
    def select_installed_plugin(self,event=None):
        sel=self.inst_tree.selection()
        if not sel: return
        iid=sel[0]; item=next((x for x in self.installed if x.get('_iid')==iid),None)
        if not item: return
        self.details.delete(*self.details.get_children()); self.details_paths.clear()
        uses=self.installed_usage_count(item)
        if item['status'].startswith('Possible match'): uses='Needs review'
        uses_text='Waiting for project scan' if item['status'].startswith('Awaiting') else f'{uses} use(s)'
        rid=self.details.insert('', 'end',values=(item['path'],uses_text,item['status'],item['format']))
        self.details_paths[rid]=item['path']
    def path_for_installed_row(self,iid):
        item=next((x for x in self.installed if x.get('_iid')==iid),None)
        return item['path'] if item else ''
    def path_for_used_row(self,iid):
        if iid.startswith('zero::'): return iid[len('zero::'):]
        # Resolve a project plugin to its installed file through the library filename.
        libs={Path(r.get('library','')).name.lower() for r in self.plugin_map.get(iid,[]) if r.get('library')}
        for item in self.installed:
            if Path(item['path']).name.lower() in libs: return item['path']
        return ''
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
    def export_installed_csv(self):
        if not self.installed: messagebox.showinfo('Nothing to export','Scan installed plugins first.'); return
        path=filedialog.asksaveasfilename(defaultextension='.csv',filetypes=[('CSV','*.csv')],title='Export installed inventory')
        if not path: return
        fields=['name','status','matched','match_type','format','path']
        with open(path,'w',newline='',encoding='utf-8-sig') as f:
            w=csv.DictWriter(f,fieldnames=fields); w.writeheader(); w.writerows({k:x.get(k,'') for k in fields} for x in self.installed)
        messagebox.showinfo('Export complete',f'CSV saved to:\n{path}')
    def export_txt(self):
        if not self.plugin_map: messagebox.showinfo('Nothing to export','Scan projects first.'); return
        path=filedialog.asksaveasfilename(defaultextension='.txt',filetypes=[('Text','*.txt')],title='Export plugin list')
        if not path: return
        with open(path,'w',encoding='utf-8') as f:
            f.write('REAPER plugin usage summary\n')
            f.write(f'Projects scanned: {len(self.project_files)}\n\n')
            for key,occ in sorted(self.plugin_map.items(),key=lambda x:(-len(x[1]),x[1][0]['plugin'].lower())):
                name=occ[0]['plugin']; identity=occ[0].get('identity_type',''); plugin_id=occ[0].get('plugin_id',''); f.write(f"{name} — {len(occ)} instance(s) · {identity} {plugin_id}\n")
                projects=sorted(set(Path(r['project']).name for r in occ))
                for proj in projects: f.write(f'  • {proj}\n')
                f.write('\n')
        messagebox.showinfo('Export complete',f'Text report saved to:\n{path}')

if __name__=='__main__':
    root=tk.Tk(); App(root); root.mainloop()