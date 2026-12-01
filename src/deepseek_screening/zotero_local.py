"""Read existing Zotero PDFs from a disposable SQLite snapshot; never write Zotero."""
import shutil
import sqlite3
import tempfile
import configparser
import json
import os
import re
from contextlib import closing
from pathlib import Path

from .intake_manifest import doi_key


def zotero_database():
    """Honor Zotero's selected profile/data directory, without changing its prefs."""
    base=Path(os.environ.get('APPDATA',Path.home()/'AppData/Roaming'))/'Zotero/Zotero'
    ini=configparser.ConfigParser()
    ini.read(base/'profiles.ini',encoding='utf-8')
    profiles=[ini[s] for s in ini.sections() if s.startswith('Profile')]
    profiles.sort(key=lambda p:p.get('Default')!='1')
    for profile in profiles:
        folder=Path(profile.get('Path',''))
        if profile.get('IsRelative')=='1':folder=base/folder
        prefs=folder/'prefs.js'
        if not prefs.is_file():continue
        values={}
        for match in re.finditer(r'user_pref\("extensions\.zotero\.(dataDir|useDataDir)",\s*(.+?)\);',prefs.read_text('utf-8')):
            try:values[match[1]]=json.loads(match[2])
            except ValueError:continue
        if values.get('useDataDir') and isinstance(values.get('dataDir'),str):
            return Path(values['dataDir'])/'zotero.sqlite'
        return Path.home()/'Zotero/zotero.sqlite'
    return Path.home()/'Zotero/zotero.sqlite'


def local_zotero_files(dois,database=None):
    database=Path(database) if database else zotero_database()
    if not database.is_file():return {'available':False,'files':[],'errors':[]}
    wanted={doi_key(d) for d in dois if doi_key(d)}
    errors=[];files=[]
    with tempfile.TemporaryDirectory(prefix='literature-zotero-read-') as directory:
        snapshot=Path(directory)/'zotero.sqlite'
        originals=[database,Path(str(database)+'-wal')]
        def signature():
            return [(p.stat().st_size,p.stat().st_mtime_ns) if p.exists() else None for p in originals]
        for _ in range(3):
            before=signature()
            shutil.copyfile(database,snapshot)
            wal=Path(str(snapshot)+'-wal')
            if originals[1].exists() and originals[1].stat().st_size:
                shutil.copyfile(originals[1],wal)
            elif wal.exists():wal.unlink()
            if before==signature():break
        else:raise ValueError('Zotero 数据库正在变化，请稍后同步')
        with closing(sqlite3.connect(str(snapshot))) as connection:
            parents=connection.execute('''SELECT i.itemID,i.key,v.value FROM items i
                JOIN itemData d USING(itemID) JOIN fields f USING(fieldID)
                JOIN itemDataValues v USING(valueID)
                WHERE f.fieldName='DOI' AND i.libraryID=1
                AND i.itemID NOT IN (SELECT itemID FROM deletedItems)''').fetchall()
            for parent_id,parent_key,doi in parents:
                doi=doi_key(doi)
                if doi not in wanted:continue
                fields=dict(connection.execute('''SELECT f.fieldName,v.value FROM itemData d
                    JOIN fields f USING(fieldID) JOIN itemDataValues v USING(valueID)
                    WHERE itemID=?''',(parent_id,)))
                creators=connection.execute('''SELECT c.firstName,c.lastName FROM itemCreators ic
                    JOIN creators c USING(creatorID) WHERE ic.itemID=? ORDER BY ic.orderIndex''',(parent_id,)).fetchall()
                metadata={'title':fields.get('title',''),'year':(re.search(r'\b\d{4}\b',fields.get('date','')) or [''])[0],
                    'journal':fields.get('publicationTitle',''),'authors':'; '.join(' '.join(filter(None,c)) for c in creators)}
                attachments=connection.execute('''SELECT a.itemID,a.key,ia.path,ia.contentType
                    FROM itemAttachments ia JOIN items a ON a.itemID=ia.itemID
                    WHERE ia.parentItemID=? AND a.itemID NOT IN (SELECT itemID FROM deletedItems)
                    ORDER BY a.itemID''',(parent_id,)).fetchall()
                for aid,key,path,content_type in attachments:
                    if not path or (content_type!='application/pdf' and not path.lower().endswith('.pdf')):continue
                    if path.startswith('storage:'):
                        folder=database.parent/'storage'/key
                        resolved=(folder/path[len('storage:'):]).resolve()
                        if not resolved.is_relative_to(folder.resolve()):continue
                    elif Path(path).is_absolute():resolved=Path(path)
                    else:
                        errors.append({'doi':doi,'attachment_key':key,'error':'linked_path_unresolved'});continue
                    if not resolved.is_file():
                        errors.append({'doi':doi,'attachment_key':key,'error':'file_missing'});continue
                    values=dict(connection.execute('''SELECT f.fieldName,v.value FROM itemData d
                        JOIN fields f USING(fieldID) JOIN itemDataValues v USING(valueID)
                        WHERE itemID=?''',(aid,)))
                    files.append({'doi':doi,'item_key':parent_key,'attachment_key':key,
                                  'path':str(resolved),'source_url':values.get('url',''),'metadata':metadata})
    return {'available':True,'files':files,'errors':errors}
