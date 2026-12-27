"""Local synthetic benchmark. Requires psutil and INDEX_CONSENT=confirmed."""
import time,psutil,io
t=time.perf_counter()
from app.main import app
from app.ml_engine import ml_engine
from PIL import Image
p=psutil.Process()
def report(label):
    global t
    print(label,round(time.perf_counter()-t,3),round(p.memory_info().peak_wset/1048576,1),flush=True)
    t=time.perf_counter()
report("startup")
buf=io.BytesIO()
Image.new("RGB",(720,720),"gray").save(buf,"JPEG")
for i in range(3):
    print(len(ml_engine.extract_faces_and_embeddings(buf.getvalue(),allow_fallback=True)))
    report("synthetic")
