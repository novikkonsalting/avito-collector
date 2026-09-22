from __future__ import annotations
from pathlib import Path
from PIL import Image,ImageOps,ImageDraw
import hashlib,io,math,logging

_logger = logging.getLogger("avito_collector")
HASH_METHOD="visualhash-64-v2"


def _flat_pixels(im)->list[int]:
    """Read an image's pixels across the supported Pillow range.

    ``Image.getdata()`` is deprecated in Pillow 12 and removed in Pillow 14; its replacement
    ``get_flattened_data()`` does not exist before Pillow 12.  pyproject allows ``Pillow>=10,<13``,
    so both names must be tolerated.  The pixel values are identical either way, therefore the
    resulting hash stays comparable across Pillow versions and HASH_METHOD does not change.
    """
    reader=getattr(im,"get_flattened_data",None) or im.getdata
    return list(reader())


def dhash_bytes(data:bytes)->str:
    """64-bit visual fingerprint: 32 edge bits + 32 absolute luminance bits.
    More robust than URL/file identity while still detecting large brightness/content shifts.
    """
    im=Image.open(io.BytesIO(data)).convert("L")
    edge=im.resize((9,4))
    px=_flat_pixels(edge); bits=[]
    for y in range(4):
        row=px[y*9:(y+1)*9]; bits.extend(row[x]>row[x+1] for x in range(8))
    lum=im.resize((8,4)); bits.extend(v>=128 for v in _flat_pixels(lum))
    n=sum((1<<i) for i,b in enumerate(bits) if b)
    return f"{n:016x}"

def hash_file(path:Path)->str:return dhash_bytes(path.read_bytes())
def hamming(a:str,b:str)->int:return (int(a,16)^int(b,16)).bit_count()
def visually_changed(old_hash,new_hash,threshold): return old_hash is not None and new_hash is not None and hamming(old_hash,new_hash)>threshold

def contact_sheet(images:list[Path], dest:Path, thumb=(240,180), cols=4):
    valid=[]
    for p in images:
        try:
            im=Image.open(p).convert("RGB"); im.thumbnail(thumb); valid.append((p,im.copy()))
        except Exception as exc:
            _logger.warning("Visual evidence could not be read for contact sheet", extra={"category":"VISUAL","operation":"contact_sheet_open","entity":str(p),"url":None,"reason":f"{type(exc).__name__}: {exc}"})
    if not valid:return None
    rows=math.ceil(len(valid)/cols); sheet=Image.new("RGB",(cols*thumb[0],rows*(thumb[1]+28)),"white"); draw=ImageDraw.Draw(sheet)
    for i,(p,im) in enumerate(valid):
        x=(i%cols)*thumb[0]; y=(i//cols)*(thumb[1]+28); sheet.paste(ImageOps.pad(im,thumb,color="white"),(x,y)); draw.text((x+4,y+thumb[1]+4),p.name[:34],fill="black")
    dest.parent.mkdir(parents=True,exist_ok=True); sheet.save(dest); return dest
