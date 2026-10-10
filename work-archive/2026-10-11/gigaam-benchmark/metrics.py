"""Normalize typography without removing substantive ASR differences."""
import re
from num2words import num2words
def normalize(text):
 text=text.lower().replace("ё","е")
 text=re.sub(r"\b\d{1,3}(?:[ \u00a0\u202f]\d{3})+\b",lambda m:re.sub(r"\s","",m.group()),text)
 text=text.replace("₽"," рублей ")
 text=re.sub(r"\d+",lambda m:num2words(int(m.group()),lang="ru"),text)
 return re.findall(r"[a-zа-я]+",text)
def distance(reference,hypothesis):
 a,b=normalize(reference),normalize(hypothesis)
 prev=list(range(len(b)+1))
 for i,x in enumerate(a,1):
  cur=[i]+[0]*len(b)
  for j,y in enumerate(b,1):cur[j]=min(prev[j]+1,cur[j-1]+1,prev[j-1]+(x!=y))
  prev=cur
 return {"reference_words":len(a),"hypothesis_words":len(b),"edit_count":prev[-1],"rate":prev[-1]/len(a) if a else (0 if not b else None)}

