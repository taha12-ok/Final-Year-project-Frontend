# %% [markdown]
# # MedAI — Honest Evaluation Notebook (v1)
#
# **What this does:** evaluates the three **already-deployed** models (no retraining) on their held-out
# test sets and produces every number the report / viva needs:
#
# | Checklist item | Output |
# |---|---|
# | #42–#51 per-class sensitivity, specificity, AUC, confusion matrices | `evaluation_table.md`, `confusion_*.png` |
# | #52–#54 one-page table with test sizes + 95% confidence intervals | `evaluation_table.md` |
# | #28–#29 int8 vs fp32 | `engine_comparison` in `eval_results.json` |
# | #37 does fracture TTA help? | `tta_comparison` |
# | #38 calibration (ECE) at T=1 vs learned T | `calibration` + `reliability_*.png` |
# | #40 how often "inconclusive (<60%)" fires | `inconclusive_rate` |
# | #41 duplicate / near-duplicate leakage between train and test | `leakage` |
# | #65–#71 out-of-domain test: gate rejection rate + max-softmax check | `ood_results.csv`, `ood_summary.md` |
# | #61 dataset counts | `dataset_counts.json` |
# | #77 heatmaps on correct + wrong cases | `cam_*.png` |
#
# ## How to run on Kaggle
# 1. **Settings → Accelerator → GPU T4** (CPU also works, just slower)
# 2. **Settings → Internet → On** (models are downloaded from the backend GitHub repo; OOD datasets via kagglehub)
# 3. **Run All** (~25–40 min). Download `/kaggle/working/medai_eval.zip` at the end.
#
# Datasets are found automatically if attached; otherwise they are downloaded (same as the training notebook).

# %%
# ── Setup ──
import os, io, json, math, random, zipfile, urllib.request, time, warnings
import numpy as np
import torch, torch.nn as nn
from torchvision import datasets, transforms, models
from PIL import Image, ImageFile
ImageFile.LOAD_TRUNCATED_IMAGES = True
warnings.filterwarnings("ignore")

SEED = 42
random.seed(SEED); np.random.seed(SEED); torch.manual_seed(SEED)
DEVICE = torch.device("cuda" if torch.cuda.is_available() else "cpu")

INPUT_ROOT = os.environ.get("MEDAI_INPUT_ROOT", "/kaggle/input")
WORK       = os.environ.get("MEDAI_WORK", "/kaggle/working")
OUT        = os.path.join(WORK, "medai_eval")
MODEL_DIR  = os.environ.get("MEDAI_MODEL_DIR", os.path.join(WORK, "medai_models"))
OFFLINE    = os.environ.get("MEDAI_OFFLINE", "0") == "1"      # local test: no downloads
QUICK      = int(os.environ.get("MEDAI_QUICK", "0"))           # >0: cap images per class (smoke test)
OOD_PER_SOURCE = 100
os.makedirs(OUT, exist_ok=True); os.makedirs(MODEL_DIR, exist_ok=True)

# Exact backend version that is deployed (models + gate files)
BACKEND_REPO   = "taha12-ok/Final-Year-project-Backend"
BACKEND_COMMIT = "6b17eb5266ae1c20cc2fa4fa068e09b4c22572d2"

BACKEND_CLASSES = {
    "fracture": ["Fractured", "Not Fractured"],
    "brain":    ["Glioma", "Meningioma", "No Tumor", "Pituitary"],
    "kidney":   ["Cyst", "Normal", "Stone", "Tumor"],
}
ALIASES = {
    "Fractured": ("fractured", "fracture", "positive"),
    "Not Fractured": ("notfractured", "notfracture", "negative", "normal", "intact"),
    "Glioma": ("glioma",), "Meningioma": ("meningioma",),
    "No Tumor": ("notumor", "healthy", "normal"), "Pituitary": ("pituitary",),
    "Cyst": ("cyst",), "Normal": ("normal",), "Stone": ("stone",), "Tumor": ("tumor",),
}
MODALITY = {"fracture": "xray", "brain": "mri", "kidney": "ct"}
SCAN_NAME = {"fracture": "X-ray", "brain": "Brain MRI", "kidney": "CT Scan"}
print("Device:", DEVICE, "| QUICK:", QUICK, "| OFFLINE:", OFFLINE)

# %%
# ── Download the deployed models + gate files from GitHub (pinned commit) ──
FILES = [
    "fracture_model.pth", "brain_model.pth", "kidney_model.pth",
    "fracture_model.onnx", "brain_model.onnx", "kidney_model.onnx",
    "fracture_model_int8.onnx", "brain_model_int8.onnx", "kidney_model_int8.onnx",
    "temperature.json", "scan_type_classifier.py", "modality.py",
    "modality_cnn.json", "modality_gate.json",
    "metrics/fracture.json", "metrics/brain.json", "metrics/kidney.json",
]
for f in FILES:
    dst = os.path.join(MODEL_DIR, f)
    if os.path.exists(dst):
        continue
    if OFFLINE:
        raise FileNotFoundError(f"{dst} missing and MEDAI_OFFLINE=1")
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    url = f"https://raw.githubusercontent.com/{BACKEND_REPO}/{BACKEND_COMMIT}/{f}"
    print("⬇", f); urllib.request.urlretrieve(url, dst)
# A retrained package (output of the retraining notebook) attached as input replaces the deployed files
CANDIDATE = None
if os.path.isdir(INPUT_ROOT):
    for dp, _, fs in os.walk(INPUT_ROOT):
        if "retrain_manifest.json" in fs: CANDIDATE = dp; break
if CANDIDATE:
    import shutil
    for f in os.listdir(CANDIDATE):
        if f.endswith((".onnx", ".pth", ".npy")) or f in ("temperature.json", "modality_cnn.json"):
            shutil.copy(os.path.join(CANDIDATE, f), os.path.join(MODEL_DIR, f))
    print("🔁 Evaluating RETRAINED models from", CANDIDATE)
else:
    print("Evaluating DEPLOYED models (backend commit", BACKEND_COMMIT[:7] + ")")
import sys; sys.path.insert(0, MODEL_DIR)
TEMPS = {k: float(v.get("temperature", 1.0)) for k, v in json.load(open(os.path.join(MODEL_DIR, "temperature.json"))).items()}
print("Learned temperatures:", TEMPS)

# %%
# ── Dataset discovery (same logic as the training notebook) ──
def _all_dirs(base, max_depth=7):
    base = base.rstrip("/"); bd = base.count("/"); out = []
    for dp, dn, _ in os.walk(base):
        if dp.count("/") - bd >= max_depth: dn[:] = []; continue
        out.append(dp)
    return out

IMG_EXT = (".jpg", ".jpeg", ".png", ".bmp")
def _has_images(d, check=80):
    for _, _, fs in os.walk(d):
        if any(f.lower().endswith(IMG_EXT) for f in fs[:check]): return True
    return False

def _child_names(d, depth=4):
    names = set(); bd = d.rstrip("/").count("/")
    for dp, dn, _ in os.walk(d):
        if dp.count("/") - bd >= depth: dn[:] = []; continue
        names.update(x.lower().strip() for x in dn)
    return names

_BAD_TAIL = {"train","test","training","testing","valid","validation","val","fractured","not fractured",
             "notfractured","cyst","normal","stone","tumor","glioma","meningioma","pituitary","notumor"}
def find_dataset(keywords, prefer=None, exclude=None):
    if not os.path.isdir(INPUT_ROOT): return None
    prefer = set(prefer or []); exclude = list(exclude or []); best, best_score = None, -1
    for dp in _all_dirs(INPUT_ROOT):
        pl = dp.lower().rstrip("/")
        if os.path.basename(pl) in _BAD_TAIL or any(ex in pl for ex in exclude): continue
        if any(k in pl for k in keywords) and _has_images(dp):
            score = dp.count("/") + 50 * len(prefer & _child_names(dp))
            if score > best_score: best, best_score = dp, score
    return best

def kagglehub_download(slug):
    if OFFLINE: return None
    try:
        import kagglehub
    except ImportError:
        os.system("pip install -q kagglehub"); import kagglehub
    print("⬇ kagglehub:", slug)
    return kagglehub.dataset_download(slug)

FRACTURE_ROOT = find_dataset(["fracture", "x-ray", "bone"], prefer={"train", "test"})
BRAIN_ROOT    = find_dataset(["brain-tumor", "brain_tumor", "brain tumor", "brainmri", "brain-mri"], prefer={"training", "testing"}, exclude=["kidney"])
KIDNEY_ROOT   = find_dataset(["kidney"], prefer={"cyst", "tumor", "stone", "normal"}, exclude=["brain"])
if not (FRACTURE_ROOT and {"train", "test"} <= _child_names(FRACTURE_ROOT)):
    FRACTURE_ROOT = kagglehub_download("bmadushanirodrigo/fracture-multi-region-x-ray-data")
if not (BRAIN_ROOT and {"training", "testing"} <= _child_names(BRAIN_ROOT)):
    BRAIN_ROOT = kagglehub_download("masoudnickparvar/brain-tumor-mri-dataset")
if not KIDNEY_ROOT:
    KIDNEY_ROOT = kagglehub_download("nazmul0087/ct-kidney-dataset-normal-cyst-tumor-and-stone")
print("FRACTURE:", FRACTURE_ROOT, "\nBRAIN:", BRAIN_ROOT, "\nKIDNEY:", KIDNEY_ROOT)

# %%
# ── Rebuild the EXACT train / val / test splits used in training ──
from sklearn.model_selection import train_test_split

def _norm(s): return s.lower().replace(" ", "").replace("_", "").replace("-", "")
def to_backend_label(folder_class, task):
    for bi, bname in enumerate(BACKEND_CLASSES[task]):
        if _norm(folder_class) in ALIASES[bname]: return bi
    raise ValueError(f"{task}: unknown class folder '{folder_class}'")

def folder_samples(root, task):
    ds = datasets.ImageFolder(root)
    m = {i: to_backend_label(c, task) for i, c in enumerate(ds.classes)}
    return [(p, m[t]) for p, t in ds.samples]

def find_sub(root, names):
    for dp, _, _ in os.walk(root):
        if os.path.basename(dp).lower().strip() in names: return dp
    return None

def cap(samples):
    if not QUICK: return samples
    out, seen = [], {}
    for p, y in samples:
        if seen.get(y, 0) < QUICK: out.append((p, y)); seen[y] = seen.get(y, 0) + 1
    return out

SPLITS = {}
# Fracture: dataset's own train / val / test folders
fr_tr, fr_va, fr_te = find_sub(FRACTURE_ROOT, {"train"}), find_sub(FRACTURE_ROOT, {"val", "valid", "validation"}), find_sub(FRACTURE_ROOT, {"test"})
SPLITS["fracture"] = {"train": folder_samples(fr_tr, "fracture"), "test": folder_samples(fr_te, "fracture"),
                      "val": folder_samples(fr_va, "fracture") if fr_va else []}
# Brain: Training folder (90/10 train/val, seed 42) + Testing folder
br_tr, br_te = find_sub(BRAIN_ROOT, {"training"}), find_sub(BRAIN_ROOT, {"testing"})
_br = datasets.ImageFolder(br_tr)
_i_tr, _i_va = train_test_split(list(range(len(_br.targets))), test_size=0.1, stratify=_br.targets, random_state=SEED)
_bm = {i: to_backend_label(c, "brain") for i, c in enumerate(_br.classes)}
SPLITS["brain"] = {"train": [(_br.samples[i][0], _bm[_br.samples[i][1]]) for i in _i_tr],
                   "val":   [(_br.samples[i][0], _bm[_br.samples[i][1]]) for i in _i_va],
                   "test":  folder_samples(br_te, "brain")}
# Kidney: one folder, random 80/10/10 split (seed 42) — exactly as in training
kid_root = None
for dp, dn, _ in os.walk(KIDNEY_ROOT):
    subs = [d for d in dn if not d.startswith(".")]
    if len(subs) >= 4 and all(_has_images(os.path.join(dp, s)) for s in subs[:4]): kid_root = dp; break
_kd = datasets.ImageFolder(kid_root)
_idx = list(range(len(_kd.targets)))
_i_tr, _i_tmp = train_test_split(_idx, test_size=0.2, stratify=_kd.targets, random_state=SEED)
_i_va, _i_te = train_test_split(_i_tmp, test_size=0.5, stratify=[_kd.targets[i] for i in _i_tmp], random_state=SEED)
_km = {i: to_backend_label(c, "kidney") for i, c in enumerate(_kd.classes)}
SPLITS["kidney"] = {s: [(_kd.samples[i][0], _km[_kd.samples[i][1]]) for i in ids]
                    for s, ids in (("train", _i_tr), ("val", _i_va), ("test", _i_te))}

COUNTS = {}
for task, sp in SPLITS.items():
    COUNTS[task] = {s: {BACKEND_CLASSES[task][c]: sum(1 for _, y in v if y == c) for c in range(len(BACKEND_CLASSES[task]))}
                    for s, v in sp.items()}
    for s in sp: sp[s] = cap(sp[s]) if s == "test" else sp[s]
json.dump(COUNTS, open(f"{OUT}/dataset_counts.json", "w"), indent=2)
print(json.dumps(COUNTS, indent=1))

# %%
# ── Inference engines: PyTorch fp32 (GPU), ONNX fp32 and ONNX int8 (CPU, as deployed) ──
import onnxruntime as ort
MEAN = np.array([0.485, 0.456, 0.406], np.float32); STD = np.array([0.229, 0.224, 0.225], np.float32)

def backend_preprocess(img):
    """Deployed preprocessing (fixed version): grayscale → 3ch → 224 → ImageNet norm."""
    img = img.convert("L").convert("RGB").resize((224, 224), Image.BILINEAR)
    a = (np.asarray(img, np.float32) / 255.0 - MEAN) / STD
    return np.ascontiguousarray(a.transpose(2, 0, 1)[None])

def load_img(p):
    with Image.open(p) as im: return im.convert("RGB")

def tta_views(x):   # x: N,C,H,W — same 3 views as onnx_engine
    return [x, x[..., ::-1], x[..., ::-1, ::-1]]

def onnx_logits(task, samples, kind="int8", tta=False):
    f = f"{task}_model_int8.onnx" if kind == "int8" else f"{task}_model.onnx"
    so = ort.SessionOptions(); so.intra_op_num_threads = os.cpu_count() or 2
    sess = ort.InferenceSession(os.path.join(MODEL_DIR, f), so, providers=["CPUExecutionProvider"])
    name = sess.get_inputs()[0].name; out = []
    for p, _ in samples:
        x = backend_preprocess(load_img(p))
        views = tta_views(x) if tta else [x]
        out.append(np.mean([sess.run(None, {name: np.ascontiguousarray(v)})[0][0] for v in views], 0))
    return np.array(out, np.float64)

def build_resnet(n):
    m = models.resnet50(weights=None); m.fc = nn.Linear(m.fc.in_features, n); return m

TORCH_MODELS = {}
def torch_model(task):
    if task not in TORCH_MODELS:
        m = build_resnet(len(BACKEND_CLASSES[task]))
        m.load_state_dict(torch.load(os.path.join(MODEL_DIR, f"{task}_model.pth"), map_location="cpu"))
        TORCH_MODELS[task] = m.eval().to(DEVICE)
    return TORCH_MODELS[task]

def torch_logits(task, samples, tta=False, bs=64):
    m = torch_model(task); out = []
    with torch.no_grad():
        for i in range(0, len(samples), bs):
            x = torch.from_numpy(np.concatenate([backend_preprocess(load_img(p)) for p, _ in samples[i:i+bs]])).to(DEVICE)
            if tta:
                lg = (m(x) + m(torch.flip(x, [3])) + m(torch.flip(x, [2, 3]))) / 3
            else:
                lg = m(x)
            out.append(lg.float().cpu().numpy())
    return np.concatenate(out).astype(np.float64)

def softmax(z, T=1.0):
    z = z / T; z = z - z.max(1, keepdims=True); e = np.exp(z); return e / e.sum(1, keepdims=True)

# %%
# ── Metrics: per-class sensitivity / specificity / AUC with 95% CIs, ECE ──
from sklearn.metrics import roc_auc_score, confusion_matrix

def wilson(k, n, z=1.96):
    if n == 0: return (float("nan"),) * 3
    p = k / n; d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d; h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return p, max(0, c - h), min(1, c + h)

def ece(probs, y, bins=15):
    conf = probs.max(1); pred = probs.argmax(1); acc = (pred == y).astype(float); e = 0.0
    edges = np.linspace(0, 1, bins + 1)
    for lo, hi in zip(edges[:-1], edges[1:]):
        m = (conf > lo) & (conf <= hi)
        if m.any(): e += m.mean() * abs(acc[m].mean() - conf[m].mean())
    return float(e)

def boot_auc(y, probs, n_boot=500):
    rng = np.random.default_rng(SEED); vals = []
    k = probs.shape[1]
    for _ in range(n_boot):
        idx = rng.integers(0, len(y), len(y))
        try:
            vals.append(roc_auc_score(y[idx], probs[idx, 1]) if k == 2 else
                        roc_auc_score(y[idx], probs[idx], multi_class="ovr", average="macro"))
        except ValueError:
            pass
    return (float(np.percentile(vals, 2.5)), float(np.percentile(vals, 97.5))) if vals else (float("nan"),) * 2

def full_metrics(task, logits, y, T=1.0):
    cls = BACKEND_CLASSES[task]; k = len(cls); probs = softmax(logits, T); pred = probs.argmax(1)
    cm = confusion_matrix(y, pred, labels=list(range(k)))
    n = len(y); acc, alo, ahi = wilson(int((pred == y).sum()), n)
    per = {}
    for c in range(k):
        tp = cm[c, c]; fn = cm[c].sum() - tp; fp = cm[:, c].sum() - tp; tn = n - tp - fn - fp
        se = wilson(int(tp), int(tp + fn)); sp = wilson(int(tn), int(tn + fp))
        prec = tp / (tp + fp) if tp + fp else float("nan")
        f1 = 2 * prec * se[0] / (prec + se[0]) if prec == prec and (prec + se[0]) else 0.0   # never predicted → F1 = 0
        try: auc = roc_auc_score((y == c).astype(int), probs[:, c])
        except ValueError: auc = float("nan")
        per[cls[c]] = {"support": int(tp + fn), "sensitivity": se[0], "sensitivity_ci": se[1:],
                       "specificity": sp[0], "specificity_ci": sp[1:], "precision": prec, "f1": f1, "auc": auc}
    try:
        mauc = roc_auc_score(y, probs[:, 1]) if k == 2 else roc_auc_score(y, probs, multi_class="ovr", average="macro")
    except ValueError:
        mauc = float("nan")
    nll = float(-np.mean(np.log(np.clip(probs[np.arange(n), y], 1e-12, 1))))
    return {"n": n, "accuracy": acc, "accuracy_ci": (alo, ahi), "macro_auc": mauc, "macro_auc_ci": boot_auc(y, probs),
            "macro_sensitivity": float(np.nanmean([v["sensitivity"] for v in per.values()])),
            "macro_specificity": float(np.nanmean([v["specificity"] for v in per.values()])),
            "macro_f1": float(np.nanmean([v["f1"] for v in per.values()])),
            "per_class": per, "confusion_matrix": cm.tolist(),
            "ece": ece(probs, y), "nll": nll, "temperature": T,
            "inconclusive_rate_below_60": float((probs.max(1) < 0.60).mean()),
            "mean_confidence": float(probs.max(1).mean())}

# %%
# ── Run: all engines on all test sets ──
RESULTS = {"backend_commit": BACKEND_COMMIT, "candidate_package": CANDIDATE, "device": str(DEVICE), "quick": QUICK, "models": {}}
LOGITS = {}
for task in ("fracture", "brain", "kidney"):
    test = SPLITS[task]["test"]; y = np.array([l for _, l in test])
    deployed_tta = task == "fracture"
    t0 = time.time()
    LOGITS[(task, "torch_fp32")] = torch_logits(task, test, tta=deployed_tta)
    LOGITS[(task, "onnx_fp32")]  = onnx_logits(task, test, "fp32", tta=deployed_tta)
    LOGITS[(task, "onnx_int8")]  = onnx_logits(task, test, "int8", tta=deployed_tta)
    if deployed_tta:
        LOGITS[(task, "onnx_int8_no_tta")] = onnx_logits(task, test, "int8", tta=False)
    r = {"test_size": len(y), "engines": {}}
    for (t, eng), lg in LOGITS.items():
        if t == task: r["engines"][eng] = full_metrics(task, lg, y, 1.0)
    # calibration: deployed engine at T=1 (production today) vs learned T
    r["calibration"] = {
        "T=1 (deployed)": {k: r["engines"]["onnx_int8"][k] for k in ("ece", "nll", "mean_confidence", "inconclusive_rate_below_60")},
        f"T={TEMPS[task]} (learned)": {k: v for k, v in full_metrics(task, LOGITS[(task, "onnx_int8")], y, TEMPS[task]).items()
                                       if k in ("ece", "nll", "mean_confidence", "inconclusive_rate_below_60")},
    }
    RESULTS["models"][task] = r
    print(f"{task}: n={len(y)}  int8 acc={r['engines']['onnx_int8']['accuracy']:.4f}  "
          f"fp32 acc={r['engines']['onnx_fp32']['accuracy']:.4f}  ({time.time()-t0:.0f}s)")

# %%
# ── Leakage check: exact / near-duplicate images between train and test (dHash, 64-bit) ──
def dhash(p, size=8):
    try:
        with Image.open(p) as im:
            a = np.asarray(im.convert("L").resize((size + 1, size), Image.BILINEAR), np.int16)
    except Exception:
        return None
    bits = (a[:, 1:] > a[:, :-1]).flatten()
    return int.from_bytes(np.packbits(bits).tobytes(), "big")

def hamming_min(test_h, train_h):
    tr = np.array(train_h, dtype=np.uint64)
    out = np.empty(len(test_h), np.int32)
    for i, h in enumerate(test_h):
        x = np.bitwise_xor(tr, np.uint64(h))
        out[i] = np.unpackbits(x.view(np.uint8)).reshape(-1, 64).sum(1).min() if len(tr) else 64
    return out

LEAK = {}
for task in ("fracture", "brain", "kidney"):
    tr = [h for h in (dhash(p) for p, _ in SPLITS[task]["train"]) if h is not None]
    te = [h for h in (dhash(p) for p, _ in SPLITS[task]["test"]) if h is not None]
    d = hamming_min(te, tr)
    LEAK[task] = {"test_images": int(len(te)),
                  "exact_duplicate_in_train": int((d == 0).sum()),
                  "near_duplicate_in_train_(hamming<=5)": int((d <= 5).sum()),
                  "share_near_duplicate": float((d <= 5).mean()) if len(d) else 0.0}
    print(task, LEAK[task])
RESULTS["leakage"] = LEAK

# %%
# ── Out-of-domain (OOD) test: does the gate stop images the models were never trained on? ──
import importlib
import scan_type_classifier as stc; import modality as mod
importlib.reload(stc); importlib.reload(mod)

def run_gate(image, expected, scan_name, grayscale_exempt=True):
    """Copy of backend gate.py (production logic). grayscale_exempt=False tests item #66."""
    image = image.convert("RGB"); scan_cls = stc.classify_scan_type(image); s = stc.saturation_stats(image)
    a = np.asarray(image.convert("L").resize((256, 256)), np.float32) / 255.0
    lap = float(np.abs(4 * a[1:-1, 1:-1] - a[:-2, 1:-1] - a[2:, 1:-1] - a[1:-1, :-2] - a[1:-1, 2:]).mean())
    colored = False
    if s["mean_sat"] >= 0.15 and s["gray_ratio"] < 0.20 and lap > 0.05:
        rgb = np.asarray(image.resize((256, 256)), np.float32) / 255.0
        sat = (rgb.max(-1) - rgb.min(-1)) / (rgb.max(-1) + 1e-6); m = sat >= 0.15
        bright = float(rgb[..., 0][m].mean() + rgb[..., 1][m].mean() + rgb[..., 2][m].mean()) / 3 if m.any() else 0.0
        colored = bright > 0.30
    if colored or lap > 0.20:
        return "rejected", scan_cls.get("label")
    if scan_cls.get("available"):
        lab, conf = scan_cls["label"], float(scan_cls["confidence"])
        if lab in ("photo", "other") and conf >= 0.65 and not (grayscale_exempt and s["mean_sat"] < 0.05):
            return "rejected", lab
        if expected and lab != expected and conf >= 0.90:
            return "warned", lab
        return "passed", lab
    g = mod.check_image(image)
    return ("passed" if g["passed"] else "rejected"), None

def sample_images(root, n):
    """Same seeded order as the retraining notebook, which trains the gate only on images after the first 100."""
    if not root: return []
    paths = sorted(os.path.join(dp, f) for dp, _, fs in os.walk(root) for f in fs if f.lower().endswith(IMG_EXT))
    random.Random(SEED).shuffle(paths); return paths[:n]

OOD_SOURCES = {
    "chest_xray":  "paultimothymooney/chest-xray-pneumonia",
    "skin_lesion": "kmader/skin-cancer-mnist-ham10000",
    "natural_photo": "prasunroy/natural-images",
    "eye_fundus":  "andrewmvd/ocular-disease-recognition-odir5k",
    "mammogram":   "kmader/mias-mammography",
}
OOD_IMAGES = {}
for name, slug in OOD_SOURCES.items():
    try:
        root = find_dataset([slug.split("/")[1]]) or kagglehub_download(slug)
        OOD_IMAGES[name] = [load_img(p) for p in sample_images(root, OOD_PER_SOURCE)]
    except Exception as e:
        print(f"⚠️ OOD source {name} skipped: {e}")
rng = np.random.default_rng(SEED)
OOD_IMAGES["random_noise"] = [Image.fromarray(rng.integers(0, 255, (256, 256, 3), dtype=np.uint8)) for _ in range(50)]
OOD_IMAGES["blank_gray"] = [Image.new("RGB", (256, 256), (v, v, v)) for v in np.linspace(10, 245, 20).astype(int)]
# wrong-modality: other tasks' test images (should at least be WARNED)
for task in ("fracture", "brain", "kidney"):
    OOD_IMAGES[f"{task}_scans"] = [load_img(p) for p, _ in SPLITS[task]["test"][:OOD_PER_SOURCE]]

def onnx_single(task):
    so = ort.SessionOptions(); so.intra_op_num_threads = os.cpu_count() or 2
    s = ort.InferenceSession(os.path.join(MODEL_DIR, f"{task}_model_int8.onnx"), so, providers=["CPUExecutionProvider"])
    n = s.get_inputs()[0].name
    def f(img):
        x = backend_preprocess(img); vs = tta_views(x) if task == "fracture" else [x]
        return np.mean([s.run(None, {n: np.ascontiguousarray(v)})[0][0] for v in vs], 0)
    return f

import csv
rows = []
for task in ("fracture", "brain", "kidney"):
    infer = onnx_single(task)
    for src, imgs in OOD_IMAGES.items():
        if src == f"{task}_scans": continue      # in-domain for this model
        for img in imgs:
            status, lab = run_gate(img, MODALITY[task], SCAN_NAME[task])
            strict, _ = run_gate(img, MODALITY[task], SCAN_NAME[task], grayscale_exempt=False)
            conf = pred = None
            if status != "rejected":
                p = softmax(infer(img)[None])[0]; conf = float(p.max()); pred = BACKEND_CLASSES[task][int(p.argmax())]
            rows.append({"model": task, "source": src, "gate": status, "gate_no_gray_exempt": strict, "gate_label": lab, "pred": pred, "conf": conf})
    # in-domain gate behaviour on this model's own test images
    for img in OOD_IMAGES[f"{task}_scans"]:
        status, lab = run_gate(img, MODALITY[task], SCAN_NAME[task])
        strict, _ = run_gate(img, MODALITY[task], SCAN_NAME[task], grayscale_exempt=False)
        rows.append({"model": task, "source": "IN_DOMAIN", "gate": status, "gate_no_gray_exempt": strict, "gate_label": lab, "pred": None, "conf": None})
with open(f"{OUT}/ood_results.csv", "w", newline="") as f:
    w = csv.DictWriter(f, fieldnames=list(rows[0])); w.writeheader(); w.writerows(rows)

def pct(a, b): return f"{100*a/b:.0f}%" if b else "—"
lines = ["# Out-of-domain test (gate + model, as deployed)\n",
         "`confident wrong` = not rejected by the gate (passed or only warned) and the model showed ≥60% confidence, so the user sees a normal-looking result with no 'inconclusive' flag.\n",
         "`Rejected w/o gray exemption` = what the gate would reject if grayscale images were no longer exempt (item #66). For IN_DOMAIN rows this is the false-rejection rate.\n",
         "| Model | Source | n | Rejected | Warned | Passed | Confident wrong (≥60%) | Rejected w/o gray exemption |", "|---|---|---|---|---|---|---|---|"]
OOD_SUMMARY = {}
for task in ("fracture", "brain", "kidney"):
    for src in sorted({r["source"] for r in rows if r["model"] == task}):
        rs = [r for r in rows if r["model"] == task and r["source"] == src]; n = len(rs)
        rej = sum(r["gate"] == "rejected" for r in rs); war = sum(r["gate"] == "warned" for r in rs)
        pas = sum(r["gate"] == "passed" for r in rs)
        cw = sum(r["conf"] is not None and r["conf"] >= 0.60 for r in rs) if src != "IN_DOMAIN" else 0
        rej2 = sum(r["gate_no_gray_exempt"] == "rejected" for r in rs)
        OOD_SUMMARY.setdefault(task, {})[src] = {"n": n, "rejected": rej, "warned": war, "passed": pas, "confident_wrong": cw, "rejected_without_gray_exemption": rej2}
        lines.append(f"| {task} | {src} | {n} | {pct(rej,n)} | {pct(war,n)} | {pct(pas,n)} | {'n/a' if src=='IN_DOMAIN' else pct(cw,n)} | {pct(rej2,n)} |")

# Max-softmax as an extra OOD check (#71): how many OOD vs in-domain would be flagged at each threshold
lines += ["\n## Max-softmax threshold (proposed extra OOD check)\n",
          "| Model | Threshold | In-domain test flagged | OOD (not rejected by gate) flagged | AUROC (in vs OOD) |", "|---|---|---|---|---|"]
for task in ("fracture", "brain", "kidney"):
    ind = softmax(LOGITS[(task, "onnx_int8")]).max(1)
    ood = np.array([r["conf"] for r in rows if r["model"] == task and r["source"] not in ("IN_DOMAIN",) and r["conf"] is not None])
    try:
        au = roc_auc_score(np.r_[np.ones(len(ind)), np.zeros(len(ood))], np.r_[ind, ood]) if len(ood) else float("nan")
    except ValueError:
        au = float("nan")
    OOD_SUMMARY.setdefault(task, {})["max_softmax_auroc"] = au
    for t in (0.6, 0.8, 0.9, 0.95, 0.99):
        lines.append(f"| {task} | {t} | {100*(ind<t).mean():.1f}% | {100*(ood<t).mean() if len(ood) else float('nan'):.1f}% | {au:.3f} |")
open(f"{OUT}/ood_summary.md", "w").write("\n".join(lines))
RESULTS["ood"] = OOD_SUMMARY
print("\n".join(lines))

# %%
# ── Figures: confusion matrices, reliability diagrams, CAM heatmaps on correct + wrong cases ──
import matplotlib; matplotlib.use("Agg")
import matplotlib.pyplot as plt

for task in ("fracture", "brain", "kidney"):
    cls = BACKEND_CLASSES[task]; m = RESULTS["models"][task]["engines"]["onnx_int8"]; cm = np.array(m["confusion_matrix"])
    fig, ax = plt.subplots(figsize=(1.6 + 1.1 * len(cls), 1.2 + 1.1 * len(cls)))
    ax.imshow(cm, cmap="Blues")
    for i in range(len(cls)):
        for j in range(len(cls)):
            ax.text(j, i, cm[i, j], ha="center", va="center", color="white" if cm[i, j] > cm.max() / 2 else "black")
    ax.set_xticks(range(len(cls))); ax.set_xticklabels(cls, rotation=30, ha="right"); ax.set_yticks(range(len(cls))); ax.set_yticklabels(cls)
    ax.set_xlabel("Predicted"); ax.set_ylabel("True"); ax.set_title(f"{task} — test set (n={m['n']}), deployed int8")
    fig.tight_layout(); fig.savefig(f"{OUT}/confusion_{task}.png", dpi=150); plt.close(fig)

    y = np.array([l for _, l in SPLITS[task]["test"]])
    fig, ax = plt.subplots(figsize=(4.5, 4.5)); ax.plot([0, 1], [0, 1], "k--", lw=1)
    for T, lab in ((1.0, "T=1 (deployed)"), (TEMPS[task], f"T={TEMPS[task]} (learned)")):
        p = softmax(LOGITS[(task, "onnx_int8")], T); conf = p.max(1); acc = (p.argmax(1) == y)
        edges = np.linspace(0, 1, 11); xs, ys = [], []
        for lo, hi in zip(edges[:-1], edges[1:]):
            mm = (conf > lo) & (conf <= hi)
            if mm.any(): xs.append(conf[mm].mean()); ys.append(acc[mm].mean())
        ax.plot(xs, ys, "o-", label=f"{lab}, ECE={ece(p, y):.3f}")
    ax.set_xlabel("Confidence"); ax.set_ylabel("Accuracy"); ax.set_title(f"Reliability — {task}"); ax.legend(fontsize=8)
    fig.tight_layout(); fig.savefig(f"{OUT}/reliability_{task}.png", dpi=150); plt.close(fig)

def cam_overlay(task, path):
    m = torch_model(task); feats = {}
    h = m.layer4.register_forward_hook(lambda _, __, o: feats.__setitem__("f", o))
    x = torch.from_numpy(backend_preprocess(load_img(path))).to(DEVICE)
    with torch.no_grad(): lg = m(x)
    h.remove(); c = int(lg.argmax(1)); f = feats["f"][0]
    cam = torch.einsum("k,khw->hw", m.fc.weight[c].detach(), f.detach()).clamp(min=0).cpu().numpy()
    cam = cam / (cam.max() + 1e-8)
    base = np.asarray(load_img(path).convert("L").resize((224, 224)), np.float32) / 255
    heat = np.asarray(Image.fromarray(np.uint8(cam * 255)).resize((224, 224), Image.BILINEAR), np.float32) / 255
    return base, heat, c

for task in ("fracture", "brain", "kidney"):
    test = SPLITS[task]["test"]; pred = softmax(LOGITS[(task, "torch_fp32")]).argmax(1)
    right = [i for i, (_, y) in enumerate(test) if pred[i] == y][:10]
    wrong = [i for i, (_, y) in enumerate(test) if pred[i] != y][:10]
    picks = [(i, "correct") for i in right] + [(i, "WRONG") for i in wrong]
    if not picks: continue
    cols = 5; rws = math.ceil(len(picks) / cols)
    fig, axes = plt.subplots(rws, cols, figsize=(cols * 2.6, rws * 2.9)); axes = np.array(axes).reshape(-1)
    for ax in axes: ax.axis("off")
    for ax, (i, tag) in zip(axes, picks):
        base, heat, c = cam_overlay(task, test[i][0])
        ax.imshow(base, cmap="gray"); ax.imshow(heat, cmap="jet", alpha=0.35)
        ax.set_title(f"{tag}\ntrue {BACKEND_CLASSES[task][test[i][1]]}\npred {BACKEND_CLASSES[task][c]}", fontsize=7)
    fig.suptitle(f"CAM heatmaps — {task} (7×7, not radiologist-validated)"); fig.tight_layout()
    fig.savefig(f"{OUT}/cam_{task}.png", dpi=130); plt.close(fig)
print("Figures saved.")

# %%
# ── One-page evaluation table (#52) + save everything ──
def f(x, d=1): return "—" if x is None or x != x else f"{100*x:.{d}f}"
def ci(t): return f"[{f(t[0])}–{f(t[1])}]"
L = [f"# MedAI — Test-set evaluation ({'RETRAINED' if CANDIDATE else 'deployed'} int8 ONNX models)\n",
     f"Backend commit `{BACKEND_COMMIT[:7]}`. 95% CIs: Wilson for proportions, bootstrap (500) for AUC. "
     "Split: fracture & brain use the dataset's own test folder; kidney uses a random 10% per-image split "
     "(not per patient — see leakage check).\n",
     "## Overall\n", "| Model | Test n | Accuracy % [95% CI] | Macro sensitivity % | Macro specificity % | Macro F1 % | Macro AUC [95% CI] | ECE (T=1) |",
     "|---|---|---|---|---|---|---|---|"]
for task in ("fracture", "brain", "kidney"):
    m = RESULTS["models"][task]["engines"]["onnx_int8"]
    L.append(f"| {task} | {m['n']} | {f(m['accuracy'])} {ci(m['accuracy_ci'])} | {f(m['macro_sensitivity'])} | {f(m['macro_specificity'])} | "
             f"{f(m['macro_f1'])} | {m['macro_auc']:.3f} [{m['macro_auc_ci'][0]:.3f}–{m['macro_auc_ci'][1]:.3f}] | {m['ece']:.3f} |")
L += ["\n## Per class\n", "| Model | Class | n | Sensitivity % [95% CI] | Specificity % [95% CI] | Precision % | F1 % | AUC |", "|---|---|---|---|---|---|---|---|"]
for task in ("fracture", "brain", "kidney"):
    for c, v in RESULTS["models"][task]["engines"]["onnx_int8"]["per_class"].items():
        L.append(f"| {task} | {c} | {v['support']} | {f(v['sensitivity'])} {ci(v['sensitivity_ci'])} | {f(v['specificity'])} {ci(v['specificity_ci'])} | "
                 f"{f(v['precision'])} | {f(v['f1'])} | {v['auc']:.3f} |")
L += ["\n## int8 vs fp32 (and fracture TTA)\n", "| Model | Engine | Accuracy % | Macro F1 % | Macro AUC |", "|---|---|---|---|---|"]
for task in ("fracture", "brain", "kidney"):
    for eng, m in RESULTS["models"][task]["engines"].items():
        L.append(f"| {task} | {eng} | {f(m['accuracy'],2)} | {f(m['macro_f1'],2)} | {m['macro_auc']:.4f} |")
L += ["\n## Calibration\n", "| Model | Setting | ECE | NLL | Mean confidence | Inconclusive (<60%) rate |", "|---|---|---|---|---|---|"]
for task in ("fracture", "brain", "kidney"):
    for k, v in RESULTS["models"][task]["calibration"].items():
        L.append(f"| {task} | {k} | {v['ece']:.4f} | {v['nll']:.4f} | {f(v['mean_confidence'])}% | {f(v['inconclusive_rate_below_60'],2)}% |")
L += ["\n## Train/test leakage (dHash)\n", "| Model | Test images | Exact duplicate in train | Near-duplicate (Hamming ≤ 5) |", "|---|---|---|---|"]
for task, v in LEAK.items():
    L.append(f"| {task} | {v['test_images']} | {v['exact_duplicate_in_train']} | {v['near_duplicate_in_train_(hamming<=5)']} ({100*v['share_near_duplicate']:.1f}%) |")
L += ["\n## Dataset counts\n", "```", json.dumps(COUNTS, indent=1), "```"]
open(f"{OUT}/evaluation_table.md", "w").write("\n".join(L))

def _clean(o):
    if isinstance(o, dict): return {str(k): _clean(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)): return [_clean(v) for v in o]
    if isinstance(o, (np.floating, float)): return None if o != o else float(o)
    if isinstance(o, np.integer): return int(o)
    return o
json.dump(_clean(RESULTS), open(f"{OUT}/eval_results.json", "w"), indent=2)
with zipfile.ZipFile(os.path.join(WORK, "medai_eval.zip"), "w", zipfile.ZIP_DEFLATED) as z:
    for fn in os.listdir(OUT): z.write(os.path.join(OUT, fn), fn)
print("\n".join(L[:12]))
print(f"\n✅ Done — download {WORK}/medai_eval.zip")
