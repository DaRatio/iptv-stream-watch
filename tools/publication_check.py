#!/usr/bin/env python3
"""Fail closed if public release includes private deployment artifacts."""
import re,sys
from pathlib import Path
root=Path(__file__).resolve().parents[1]
errors=[]
private={'config','data','logs','backups','.venv','__pycache__','.git'}
patterns=[('private network or host',r'192\.168\.50\.|10\.8\.0\.|uss-excelsior|\bgptops\b|\brhanes\b'),('private provider',r'layerseven[wxyz]?\.com|port8k\.xyz|fire4k\.xyz|me-tv\.me|Working CF Hosts|US\| ENTERTAINMENT'),('possible embedded credential',r'(?i)(?:password|username)\s*[:=]\s*["\x27](?!example|changeme|test|demo)[^"\x27\n]{5,}["\x27]')]
for file in root.rglob('*'):
 if not file.is_file():continue
 rel=file.relative_to(root)
 if any(x in private for x in rel.parts):
  if '.git' not in rel.parts:errors.append(f'private directory present: {rel}')
  continue
 if file.suffix in {'.cred','.key','.db','.sqlite','.sqlite3','.log'} or '.pre-' in file.name:errors.append(f'private or backup file: {rel}');continue
 if file.suffix not in {'.py','.js','.html','.css','.md','.json','.service','.svg','.webmanifest','.txt','.gitattributes','.gitignore'}:continue
 try:data=file.read_text(encoding='utf8')
 except UnicodeError:errors.append(f'non-text source: {rel}');continue
 for label,pattern in patterns:
  if rel.as_posix()=='tools/publication_check.py':continue
  if re.search(pattern,data,re.I):errors.append(f'{rel}: {label}')
if errors:
 print('PUBLICATION BLOCKED');print('\n'.join(errors));sys.exit(1)
print('Automated public-source marker scan passed; review staged changes before publishing.')
