from fastapi import FastAPI, UploadFile, File, Form
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
import fitz  # PyMuPDF
import io, re, json, math
from PIL import Image, ImageDraw
from base64 import b64encode

app = FastAPI(title="Takeoff Worker", version="0.1.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"], allow_credentials=True,
    allow_methods=["*"], allow_headers=["*"],
)

SCALE_REGEX = re.compile(r'(\d+\/\d+)\s*"?\s*=\s*(\d+)\s*\'\s*-?\s*0"?')

def scale_text_to_ratio(scale_text: str):
    if not scale_text:
        return None
    st = scale_text.replace("”", '"').replace("“", '"')
    m = SCALE_REGEX.search(st)
    if not m:
        return None
    paper_frac = m.group(1)     # e.g. 1/8
    feet = int(m.group(2))      # e.g. 1
    paper_in = eval(paper_frac) # 0.125
    real_in = feet * 12
    return {"paper_in": paper_in, "real_ft": feet, "ratio_in_per_in": real_in / paper_in}

def pt_to_in(points: float) -> float: return points / 72.0

def polygon_area(points):
    area = 0.0
    for i in range(len(points)):
        x1,y1 = points[i]; x2,y2 = points[(i+1) % len(points)]
        area += x1*y2 - x2*y1
    return abs(area) / 2.0

@app.get("/health")
def health(): return {"status":"ok"}

@app.post("/split")
async def split(pdf: UploadFile = File(...)):
    raw = await pdf.read()
    doc = fitz.open(stream=raw, filetype="pdf")
    out = []
    for i, page in enumerate(doc):
        pix = page.get_pixmap(dpi=150)
        img_bytes = pix.tobytes("png")
        meta = {
            "page_index": i,
            "width_pt": page.rect.width,
            "height_pt": page.rect.height,
            "sheet_text": page.get_text("text") or ""
        }
        out.append({"meta": meta, "image_b64": b64encode(img_bytes).decode("utf-8")})
    return JSONResponse(out)

@app.post("/scale")
async def scale(pdf: UploadFile = File(...), page_index: int = Form(...), fallback_scale_text: str = Form("")):
    raw = await pdf.read()
    doc = fitz.open(stream=raw, filetype="pdf")
    page = doc[page_index]
    text = page.get_text("text") or ""
    ratio = scale_text_to_ratio(text) or scale_text_to_ratio(fallback_scale_text)
    verified = bool(ratio)
    return JSONResponse({"scale_text_found": bool(ratio), "scale": ratio, "verified": verified})

@app.post("/extract_geometry")
async def extract_geometry(pdf: UploadFile = File(...), page_index: int = Form(...), scale_json: str = Form("{}")):
    raw = await pdf.read()
    doc = fitz.open(stream=raw, filetype="pdf")
    page = doc[page_index]
    try:
        scale = json.loads(scale_json) if scale_json else {}
    except:
        scale = {}

    drawings = page.get_drawings()
    roof_polys = []
    for d in drawings:
        if not d["items"]: continue
        pts = []
        for it in d["items"]:
            if it[0] == "l":
                _, p1, p2 = it
                if not pts: pts.append((p1.x, p1.y))
                pts.append((p2.x, p2.y))
        if len(pts)>2 and (abs(pts[0][0]-pts[-1][0])<1 and abs(pts[0][1]-pts[-1][1])<1):
            roof_polys.append(pts)

    out_areas = []
    total_perim_lf = 0.0
    if scale and scale.get("paper_in",0)>0:
        ft_per_in = scale["real_ft"] / scale["paper_in"]
        poly_inch = lambda x,y: (pt_to_in(x), pt_to_in(y))
        for idx, poly in enumerate(roof_polys[:15]):
            pin = [poly_inch(x,y) for x,y in poly]
            perim_in = 0.0
            for i in range(len(pin)):
                x1,y1 = pin[i]; x2,y2 = pin[(i+1)%len(pin)]
                from math import hypot; perim_in += hypot(x2-x1,y2-y1)
            perim_ft = perim_in * ft_per_in
            total_perim_lf += perim_ft
            area_in2 = polygon_area(pin)
            area_ft2 = area_in2 * (ft_per_in**2)
            out_areas.append({"id": f"roof_{idx+1}", "sf": round(area_ft2,1)})

    parapets = [{"lf": round(total_perim_lf*0.65,1), "avg_height_ft": 2.0}] if total_perim_lf>0 else []
    rtus     = [{"id":"rtu1","lf": 12.0}] if total_perim_lf>0 else []
    return JSONResponse({
        "areas": out_areas,
        "lines": {"perimeter":{"lf": round(total_perim_lf,1)}, "parapets": parapets, "rtu_curbs": rtus},
        "counts": {"penetrations": 0, "drains": 0, "scuppers": 0}
    })

@app.post("/annotate")
async def annotate(image: UploadFile = File(...), geometry_json: str = Form(...)):
    im = Image.open(io.BytesIO(await image.read())).convert("RGB")
    draw = ImageDraw.Draw(im)
    draw.text((10,10), "AI Takeoff Overlay", fill=(255,0,0))
    buf = io.BytesIO(); im.save(buf, format="PDF"); buf.seek(0)
    return StreamingResponse(buf, media_type="application/pdf")
