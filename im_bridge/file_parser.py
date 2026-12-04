"""Bounded, offline file extraction. Never executes an uploaded file or extracts paths."""
from __future__ import annotations
from dataclasses import dataclass
from email import policy
from email.parser import BytesParser
import gzip
import io
import json
from pathlib import PurePosixPath
import re
import shutil
import subprocess
import tarfile
import tempfile
import zipfile
from html.parser import HTMLParser
from xml.etree import ElementTree as ET

MAX_TEXT = 16000
MAX_EXPANDED = 32 * 1024 * 1024
MAX_MEMBERS = 128
PREVIEW_MIME = 'application/vnd.sam.file-preview+json'

class ParseLimit(ValueError): pass

@dataclass
class ArchiveBudget:
    members: int = MAX_MEMBERS
    size: int = MAX_EXPANDED

    def reserve(self, members, size):
        if members > self.members or size > self.size or size < 0:
            raise ParseLimit("archive_expansion_limit")
        self.members -= members
        self.size -= size


def _mail_bodies(part):
    if part.get_content_disposition() == "attachment" or part.get_filename() or part.get_content_maintype() == "message":
        return
    if part.is_multipart():
        if part.get_content_subtype() in ("related", "alternative"):
            body = part.get_body(preferencelist=("plain",))
            if body is not None and not body.get_filename():
                yield body.get_content()
        else:
            for child in part.iter_parts():
                yield from _mail_bodies(child)
    elif part.get_content_type() == "text/plain":
        yield part.get_content()


class HTMLText(HTMLParser):
    def __init__(self):
        super().__init__(); self.fragments=[]; self.hidden=0
    def handle_starttag(self, tag, attrs):
        if tag in ('script','style'): self.hidden+=1
        if tag in ('p','div','br','tr','li','h1','h2','h3'): self.fragments.append('\n')
    def handle_endtag(self, tag):
        if tag in ('script','style'): self.hidden=max(0,self.hidden-1)
    def handle_data(self, data):
        if not self.hidden: self.fragments.append(data)

def plain(data):
    if data.startswith((b'\xff\xfe',b'\xfe\xff')): return data.decode('utf-16')
    for encoding in ('utf-8-sig','gb18030'):
        try:
            text=data.decode(encoding)
            if '\x00' not in text and sum(ord(c)<32 and c not in '\n\r\t\f' for c in text) <= max(1,len(text)//100):return text
        except UnicodeError: pass
    raise ValueError('binary_or_unknown_encoding')

def xml(data):
    if b'<!DOCTYPE' in data.replace(b'\x00',b'').upper() or b'<!ENTITY' in data.replace(b'\x00',b'').upper(): raise ParseLimit('xml_entities')
    return ET.fromstring(data)

def safe_name(name):
    path=PurePosixPath(name.replace('\\','/'))
    if path.is_absolute() or '..' in path.parts or ':' in name or any(ord(c)<32 for c in name):raise ParseLimit('unsafe_archive_path')
    return name

def command(argv, cwd):
    # Tools are fixed by our dispatcher, never by document names or contents.
    with tempfile.TemporaryFile() as output:
        subprocess.run(argv, cwd=cwd, stdout=output, stderr=subprocess.DEVNULL, timeout=12, check=True)
        output.seek(0)
        data = output.read(1024*1024+1)
    if len(data)>1024*1024:raise ParseLimit('converter_output_limit')
    return data

def extract(data, filename, depth=0, *, budget=None, prepaid_tar=False):
    budget = budget if budget is not None else ArchiveBudget()
    ext=PurePosixPath(filename.lower()).suffix
    if not data:return '', 'empty', '文件为空。'
    if not prepaid_tar and data.startswith(b'%PDF-'):
        if not shutil.which('pdftotext'):return '', 'dependency_missing', '缺少 PDF 文本解析器。'
        with tempfile.TemporaryDirectory(prefix='sam-parse-') as folder:
            from pathlib import Path
            Path(folder,'input.pdf').write_bytes(data)
            text=command(['pdftotext','-f','1','-l','50','-layout','input.pdf','-'],folder).decode('utf-8','replace')
        return text,'parsed' if text.strip() else 'needs_ocr','PDF 最多读取前 50 页；无文字层的扫描件需要 OCR。'
    if ext == '.xls':
        try:import xlrd
        except ImportError:return '', 'dependency_missing','缺少 XLS 解析组件 xlrd。'
        book=xlrd.open_workbook(file_contents=data,on_demand=True)
        output=[]
        try:
            for sheet in book.sheets():
                output.append('['+sheet.name+']')
                for row in range(sheet.nrows):
                    output.append('\t'.join(str(v) for v in sheet.row_values(row)))
                    if sum(map(len,output))>MAX_TEXT:return '\n'.join(output),'partial','表格内容已截断；不执行公式或宏。'
            return '\n'.join(output),'parsed','读取单元格存储值，不执行公式或宏。'
        finally:book.release_resources()
    if not prepaid_tar and zipfile.is_zipfile(io.BytesIO(data)):
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            members=archive.infolist()
            budget.reserve(len(members), sum(x.file_size for x in members))
            for x in members:
                safe_name(x.filename)
                if (x.external_attr>>16)&0o170000 == 0o120000:raise ParseLimit('archive_link')
                if x.flag_bits&1:return '', 'encrypted', '压缩包或文档已加密。'
                if x.file_size>max(1024*1024,x.compress_size*200):raise ParseLimit('archive_ratio_limit')
            names=set(archive.namelist())
            if 'word/document.xml' in names:
                root=xml(archive.read('word/document.xml'))
                text='\n'.join(''.join(n.itertext()) for n in root.iter() if n.tag.endswith('}p'))
                return text,'parsed','已提取 Word 正文；嵌入图片、批注和修订未保证完整。'
            if 'xl/workbook.xml' in names:
                strings=[]
                if 'xl/sharedStrings.xml' in names:
                    strings=[''.join(n.itertext()) for n in xml(archive.read('xl/sharedStrings.xml')).iter() if n.tag.endswith('}si')]
                output=[]
                for name in sorted(n for n in names if re.fullmatch(r'xl/worksheets/sheet\d+\.xml',n)):
                    output.append('['+name+']')
                    for row in xml(archive.read(name)).iter():
                        if not row.tag.endswith('}row'):continue
                        cells=[]
                        for cell in row:
                            value=next((n.text or '' for n in cell if n.tag.endswith('}v')),'')
                            if cell.get('t')=='s': value=strings[int(value)] if value.isdigit() and int(value)<len(strings) else '[无效共享文本]'
                            if cell.get('t')=='inlineStr':value=''.join(cell.itertext())
                            formula=next((n.text or '' for n in cell if n.tag.endswith('}f')),'')
                            cells.append(cell.get('r','')+': '+value+(' [公式: '+formula+']' if formula else ''))
                        output.append('\t'.join(cells))
                        if sum(map(len,output))>MAX_TEXT:return '\n'.join(output),'partial','表格内容超出读取预算；公式只读取缓存值，不执行重算。'
                return '\n'.join(output),'parsed','公式只读取缓存值，不执行宏或重算。'
            slides=sorted((n for n in names if re.fullmatch(r'ppt/slides/slide\d+\.xml',n)),key=lambda n:int(re.search(r'(\d+)\.xml',n)[1]))
            if slides:
                return '\n\n'.join('['+n+']\n'+'\n'.join(t.text or '' for t in xml(archive.read(n)).iter() if t.tag.endswith('}t')) for n in slides),'parsed','已提取幻灯片文字；图片、图表与版式未完整解析。'
            if 'content.xml' in names and ('mimetype' in names or ext in ('.odt','.ods','.odp')):
                return ' '.join(xml(archive.read('content.xml')).itertext()),'parsed','已提取 OpenDocument 文字。'
            if depth>=1:return '\n'.join(x.filename for x in members),'partial','嵌套压缩包只列目录，不递归展开。'
            output=[]
            for member in members:
                if member.is_dir():continue
                text,state,note=extract(archive.read(member),member.filename, depth+1, budget=budget)
                output.append(f'[{member.filename}] ({state}) {note}\n{text}')
                if sum(map(len,output))>MAX_TEXT:break
            return '\n\n'.join(output),'partial','压缩包按预算读取成员；未读取的内容不能视为已检查。'
    if not prepaid_tar and data.startswith(b'\x1f\x8b'):
        if depth>=1:return '', 'partial','嵌套压缩文件未展开。'
        with gzip.GzipFile(fileobj=io.BytesIO(data)) as source:
            expanded = source.read(budget.size + 1)
        budget.reserve(0, len(expanded))
        if filename.lower().endswith((".tar.gz", ".tgz")):
            # Gzip is the compression layer of this TAR. Its uncompressed
            # bytes, including headers/padding, have already been counted.
            return extract(expanded, "archive.tar", depth, budget=budget, prepaid_tar=True)
        return extract(expanded, filename[:-3] if ext == ".gz" else "data", depth+1, budget=budget)
    if ext in ('.tar','.tgz'):
        with tarfile.open(fileobj=io.BytesIO(data),mode='r:' if prepaid_tar else 'r:*') as archive:
            output=[]
            for member in archive:
                safe_name(member.name)
                budget.reserve(1, 0 if prepaid_tar else member.size)
                if member.size < 0 or member.size > MAX_EXPANDED:
                    raise ParseLimit("archive_expansion_limit")
                if member.isdir():continue
                if not member.isfile():raise ParseLimit('archive_link_or_device')
                if depth>=1:output.append(member.name);continue
                text,state,note=extract(archive.extractfile(member).read(),member.name,depth+1,budget=budget)
                output.append(f'[{member.name}] ({state}) {note}\n{text}')
                if sum(map(len,output))>MAX_TEXT:break
            return '\n\n'.join(output),'partial','压缩包按预算读取，未执行成员文件。'
    if ext in ('.doc','.rtf'):
        if not shutil.which('textutil'):return '', 'dependency_missing','缺少旧版 Word/RTF 转换器。'
        with tempfile.TemporaryDirectory(prefix='sam-parse-') as folder:
            from pathlib import Path
            Path(folder,'input'+ext).write_bytes(data)
            return command(['textutil','-convert','txt','-stdout','input'+ext],folder).decode('utf-8','replace'),'parsed','已提取文字，未执行宏或嵌入对象。'
    if ext in ('.eml',):
        message = BytesParser(policy=policy.default).parsebytes(data)
        output = [str(message.get("Subject", "")), *_mail_bodies(message)]
        return "\n".join(output), "parsed", "已提取邮件主题与纯文本正文，跳过附件和附加邮件。"
    try:text=plain(data)
    except (ValueError,UnicodeError):return '', 'unsupported','原件已保留；此二进制格式暂无可用正文解析器。'
    if ext in ('.html','.htm','.xhtml'):
        parser=HTMLText();parser.feed(text);text=''.join(parser.fragments)
    return text,'parsed','按文本读取，不执行代码、脚本、链接或公式。'

def parse(data,filename):
    try:
        text,status,note=extract(data,filename)
        truncated=len(text)>MAX_TEXT
        if truncated:status='partial';note+=' 正文已截断。'
        return {'version':1,'status':status,'text':text[:MAX_TEXT],'note':note,'truncated':truncated}
    except ParseLimit:
        return {'version':1,'status':'limit_exceeded','text':'','note':'文件结构超过安全解析限制；原件已保留。','truncated':False}
    except Exception:
        return {'version':1,'status':'unreadable','text':'','note':'文件损坏、加密或转换失败；原件已保留。','truncated':False}
