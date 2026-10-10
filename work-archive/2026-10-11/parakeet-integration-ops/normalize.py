import difflib,subprocess
from pathlib import Path
root=Path(__file__).resolve().parents[1]/'parakeet-integration'
# Preserve legacy files' tracked line endings; avoid unrelated normalization.
(root/'.git/info/attributes').write_text('* -text\n',encoding='utf-8')
subprocess.run(['git','config','core.autocrlf','false'],cwd=root,check=True)
tracked=subprocess.check_output(['git','ls-files','-z'],cwd=root).decode().split('\0')
for name in tracked:
    path=root/name
    if not name or not path.is_file():
        continue
    original=subprocess.check_output(['git','show','HEAD:'+name],cwd=root)
    data=path.read_bytes()
    original_lf=original.replace(b'\r\n',b'\n')
    current_lf=data.replace(b'\r\n',b'\n')
    if current_lf==original_lf:
        path.write_bytes(original)
    else:
        old_lines=original.splitlines(keepends=True)
        old_clean=original_lf.splitlines(keepends=True)
        new_clean=current_lf.splitlines(keepends=True)
        ending=b'\r\n' if original.count(b'\r\n')>original.count(b'\n')/2 else b'\n'
        output=[]
        for op,a,b,c,d in difflib.SequenceMatcher(a=old_clean,b=new_clean,autojunk=False).get_opcodes():
            if op=='equal':
                output.extend(old_lines[a:b])
            else:
                output.extend(line.replace(b'\n',ending) for line in new_clean[c:d])
        path.write_bytes(b''.join(output))
subprocess.run(['git','config','core.whitespace','blank-at-eol,blank-at-eof,space-before-tab,cr-at-eol'],cwd=root,check=True)
print('LEGACY_LINE_ENDINGS_PRESERVED')
