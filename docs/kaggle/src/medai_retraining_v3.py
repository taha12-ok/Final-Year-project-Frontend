# %% [markdown]
# # MedAI — Retraining v3 (audit fixes)
#
# Retrains the three ResNet50 models and the scan-type gate with the fixes from the FYP audit:
#
# | Fix | Checklist |
# |---|---|
# | MURA **normals only** (abnormal ≠ fracture, so MURA positives are no longer labelled "Fractured"); normals capped so classes stay balanced | #34, #35 |
# | **No label smoothing** → temperature can be fitted honestly; ECE reported before/after | #38 |
# | **Discriminative learning rates** (backbone 1e-4, head 1e-3) | #36 |
# | **Duplicate / near-duplicate removal** between train and val/test (dHash) | #41 |
# | **Kidney: approximate patient-level split** — the dataset has no patient IDs, so near-identical CT slices are clustered and whole clusters go to one split | #30–#32 |
# | **Fracture ablation:** frozen vs partial vs full fine-tune ResNet50, plus **EfficientNet-B0** — accuracy, sensitivity, specificity, F1, inference time | #55–#60 |
# | **TTA tested** (on vs off) | #37 |
# | Per-class **test** sensitivity / specificity / AUC / confusion matrix saved in `metrics/*.json` | #42–#53 |
# | **Gate retrained** with real photos + real out-of-domain scans (chest X-ray, mammogram, fundus, skin) as "other" instead of the "fingers" dataset | #65 |
# | Exact dataset counts + split files saved | #61, #127 |
#
# ## How to run on Kaggle
# 1. **Settings → Accelerator → GPU T4 x2** and **Internet → On**
# 2. **Run All** (~1.5–2.5 h). Keep `FAST_TEST = False` for the real run.
# 3. **Save Version → Save & Run All (Commit)**, then download `medai_v3_package.zip` from Output.
# 4. Then run the **Evaluation notebook** with this output attached (Add Input → your notebook output) to get the full report on the new models.
#
# The deployed backend expects ResNet50 (CAM heatmap uses its `fc` layer), so the production models stay ResNet50; EfficientNet-B0 is for the comparison table.

# %%
# ── Setup ──
import os, json, math, random, time, zipfile, warnings, subprocess, sys
import numpy as np
import torch, torch.nn as nn
from torch.utils.data import Dataset, DataLoader
from torchvision import datasets, transforms, models
from PIL import Image, ImageFile, ImageDraw, ImageFilter
ImageFile.LOAD_TRUNCATED_IMAGES = True
warnings.filterwarnings("ignore")

SEED = 42
def seed_all(s=SEED):
    random.seed(s); np.random.seed(s); torch.manual_seed(s); torch.cuda.manual_seed_all(s)
seed_all()
DEVICE = torch.device("cuda" if torch.cuda.is_available() else "cpu")

INPUT_ROOT = os.environ.get("MEDAI_INPUT_ROOT", "/kaggle/input")
WORK       = os.environ.get("MEDAI_WORK", "/kaggle/working")
OUT        = os.path.join(WORK, "medai_v3")
OFFLINE    = os.environ.get("MEDAI_OFFLINE", "0") == "1"
PRETRAINED = os.environ.get("MEDAI_NO_PRETRAINED", "0") != "1"

FAST_TEST  = os.environ.get("MEDAI_FAST", "0") == "1"   # smoke test: tiny caps, 1 epoch
EPOCHS     = 1 if FAST_TEST else 12          # production models (early stopping on val macro-F1)
ABL_EPOCHS = 1 if FAST_TEST else 8           # each ablation variant
BATCH      = 8 if FAST_TEST else 64
WORKERS    = 0 if FAST_TEST else 4
CAP_PER_CLASS = 12 if FAST_TEST else None    # FAST_TEST only
LR_BACKBONE, LR_HEAD = 1e-4, 1e-3
LABEL_SMOOTHING = 0.0
DEDUP_HAMMING = 3            # train image removed if this close to any val/test image
KIDNEY_GROUP_HAMMING = 8     # CT slices this similar are treated as the same patient
RUN_ABLATION = True
OOD_EVAL_RESERVED = 100      # first N (seeded) images of each OOD source are kept for the evaluation notebook

if DEVICE.type != "cuda" and not FAST_TEST:
    raise RuntimeError("GPU not found — Settings → Accelerator → GPU T4 x2, then Run All again.")
os.makedirs(f"{OUT}/metrics", exist_ok=True); os.makedirs(f"{OUT}/splits", exist_ok=True)
print("Device:", DEVICE, "| FAST_TEST:", FAST_TEST, "| epochs:", EPOCHS)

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

# %%
# ── Dataset discovery (attached inputs first, kagglehub download otherwise) ──
IMG_EXT = (".jpg", ".jpeg", ".png", ".bmp")
def _all_dirs(base, max_depth=7):
    base = base.rstrip("/"); bd = base.count("/"); out = []
    for dp, dn, _ in os.walk(base):
        if dp.count("/") - bd >= max_depth: dn[:] = []; continue
        out.append(dp)
    return out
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
def find_sub(root, names):
    for dp, _, _ in os.walk(root or ""):
        if os.path.basename(dp).lower().strip() in names: return dp
    return None

FRACTURE_ROOT = find_dataset(["fracture", "x-ray", "bone"], prefer={"train", "test"})
BRAIN_ROOT    = find_dataset(["brain-tumor", "brain_tumor", "brain tumor", "brainmri", "brain-mri"], prefer={"training", "testing"}, exclude=["kidney"])
KIDNEY_ROOT   = find_dataset(["kidney"], prefer={"cyst", "tumor", "stone", "normal"}, exclude=["brain"])
MURA_ROOT     = find_dataset(["mura-v1", "mura_v1", "mura"], prefer={"train"})
if not (FRACTURE_ROOT and {"train", "test"} <= _child_names(FRACTURE_ROOT)):
    FRACTURE_ROOT = kagglehub_download("bmadushanirodrigo/fracture-multi-region-x-ray-data")
if not (BRAIN_ROOT and {"training", "testing"} <= _child_names(BRAIN_ROOT)):
    BRAIN_ROOT = kagglehub_download("masoudnickparvar/brain-tumor-mri-dataset")
if not KIDNEY_ROOT:
    KIDNEY_ROOT = kagglehub_download("nazmul0087/ct-kidney-dataset-normal-cyst-tumor-and-stone")
if not MURA_ROOT:
    try: MURA_ROOT = kagglehub_download("cjinny/mura-v11")
    except Exception as e: print("⚠️ MURA unavailable:", e); MURA_ROOT = None
print("FRACTURE:", FRACTURE_ROOT, "\nBRAIN:", BRAIN_ROOT, "\nKIDNEY:", KIDNEY_ROOT, "\nMURA:", MURA_ROOT)

# Out-of-domain sources for the gate ("photo" and "other" classes)
OOD_SOURCES = {
    "natural_photo": ("photo", "prasunroy/natural-images"),
    "chest_xray":    ("other", "paultimothymooney/chest-xray-pneumonia"),
    "skin_lesion":   ("other", "kmader/skin-cancer-mnist-ham10000"),
    "eye_fundus":    ("other", "andrewmvd/ocular-disease-recognition-odir5k"),
    "mammogram":     ("other", "kmader/mias-mammography"),
}
OOD_ROOTS = {}
for name, (_, slug) in OOD_SOURCES.items():
    OOD_ROOTS[name] = find_dataset([slug.split("/")[1]])
    if OOD_ROOTS[name]: continue
    try: OOD_ROOTS[name] = kagglehub_download(slug)
    except Exception as e: print(f"⚠️ {name} unavailable: {e}"); OOD_ROOTS[name] = None

def seeded_paths(root):
    """Deterministic order shared with the evaluation notebook (eval uses the first OOD_EVAL_RESERVED)."""
    if not root: return []
    ps = sorted(os.path.join(dp, f) for dp, _, fs in os.walk(root) for f in fs if f.lower().endswith(IMG_EXT))
    random.Random(SEED).shuffle(ps); return ps

# %%
# ── Perceptual hashing (dHash) for duplicate removal and kidney patient clustering ──
def dhash(p, size=8):
    try:
        with Image.open(p) as im:
            a = np.asarray(im.convert("L").resize((size + 1, size), Image.BILINEAR), np.int16)
    except Exception:
        return None
    return int.from_bytes(np.packbits((a[:, 1:] > a[:, :-1]).flatten()).tobytes(), "big")

_POP = np.array([bin(i).count("1") for i in range(256)], np.uint8)
def hamming_to_all(h, arr):
    x = np.bitwise_xor(arr, np.uint64(h)).view(np.uint8).reshape(-1, 8)
    return _POP[x].sum(1)

def remove_near_duplicates(train, others, thr=DEDUP_HAMMING):
    """Drop train samples within `thr` bits of any val/test image, and exact duplicates inside train."""
    oh = np.array([h for h in (dhash(p) for p, _ in others) if h is not None], np.uint64)
    keep, seen, dropped_leak, dropped_dup = [], set(), 0, 0
    for p, y in train:
        h = dhash(p)
        if h is None: continue
        if len(oh) and hamming_to_all(h, oh).min() <= thr: dropped_leak += 1; continue
        if h in seen: dropped_dup += 1; continue
        seen.add(h); keep.append((p, y))
    return keep, {"removed_near_dup_of_val_or_test": dropped_leak, "removed_exact_dup_within_train": dropped_dup}

def cluster_groups(paths, thr):
    """Union-find over images whose dHash differ by ≤ thr bits → pseudo-patient groups."""
    hs = np.array([dhash(p) or 0 for p in paths], np.uint64); n = len(hs); parent = list(range(n))
    def find(i):
        while parent[i] != i: parent[i] = parent[parent[i]]; i = parent[i]
        return i
    for i in range(n):
        if i + 1 >= n: break
        close = np.nonzero(hamming_to_all(hs[i], hs[i + 1:]) <= thr)[0] + i + 1
        for j in close:
            a, b = find(i), find(int(j))
            if a != b: parent[b] = a
    return [find(i) for i in range(n)]

# %%
# ── Build splits ──
from sklearn.model_selection import train_test_split, StratifiedGroupKFold
def _norm(s): return s.lower().replace(" ", "").replace("_", "").replace("-", "")
def to_label(folder, task):
    for bi, b in enumerate(BACKEND_CLASSES[task]):
        if _norm(folder) in ALIASES[b]: return bi
    raise ValueError(f"{task}: unknown class folder {folder}")
def folder_samples(root, task):
    ds = datasets.ImageFolder(root); m = {i: to_label(c, task) for i, c in enumerate(ds.classes)}
    return [(p, m[t]) for p, t in ds.samples]
def cap(samples):
    if not CAP_PER_CLASS: return samples
    out, c = [], {}
    for p, y in samples:
        if c.get(y, 0) < CAP_PER_CLASS: out.append((p, y)); c[y] = c.get(y, 0) + 1
    return out

SPLITS, SPLIT_NOTES = {}, {}

# Fracture
fr_train = folder_samples(find_sub(FRACTURE_ROOT, {"train"}), "fracture")
fr_val_dir = find_sub(FRACTURE_ROOT, {"val", "valid", "validation"})
fr_test = folder_samples(find_sub(FRACTURE_ROOT, {"test"}), "fracture")
if fr_val_dir:
    fr_val = folder_samples(fr_val_dir, "fracture")
else:
    fr_train, fr_val = train_test_split(fr_train, test_size=0.1, stratify=[y for _, y in fr_train], random_state=SEED)
# MURA normals only (study_*_negative); capped so Not-Fractured ≤ 1.5 × Fractured
mura_normals = []
if MURA_ROOT:
    mtrain = find_sub(MURA_ROOT, {"train"})
    for dp, _, fs in os.walk(mtrain or ""):
        if dp.lower().rstrip("/").endswith("_negative"):
            mura_normals += [os.path.join(dp, f) for f in fs if f.lower().endswith(IMG_EXT)]
    random.Random(SEED).shuffle(mura_normals)
n_frac = sum(y == 0 for _, y in fr_train); n_norm = sum(y == 1 for _, y in fr_train)
mura_cap = max(0, int(1.5 * n_frac) - n_norm)
mura_used = [(p, 1) for p in mura_normals[:mura_cap]]
SPLIT_NOTES["fracture"] = {"mura_normals_available": len(mura_normals), "mura_normals_added": len(mura_used),
                           "mura_abnormal_added": 0}
fr_train = fr_train + mura_used
fr_train, dd = remove_near_duplicates(cap(fr_train), fr_val + fr_test); SPLIT_NOTES["fracture"].update(dd)
SPLITS["fracture"] = {"train": fr_train, "val": cap(fr_val), "test": cap(fr_test)}

# Brain
br_all = folder_samples(find_sub(BRAIN_ROOT, {"training"}), "brain")
br_tr, br_va = train_test_split(br_all, test_size=0.1, stratify=[y for _, y in br_all], random_state=SEED)
br_te = folder_samples(find_sub(BRAIN_ROOT, {"testing"}), "brain")
br_tr, dd = remove_near_duplicates(cap(br_tr), br_va + br_te); SPLIT_NOTES["brain"] = dd
SPLITS["brain"] = {"train": br_tr, "val": cap(br_va), "test": cap(br_te)}

# Kidney — look for patient IDs first (#30); otherwise cluster near-identical slices
kid_root = None
for dp, dn, _ in os.walk(KIDNEY_ROOT):
    subs = [d for d in dn if not d.startswith(".")]
    if len(subs) >= 4 and all(_has_images(os.path.join(dp, s)) for s in subs[:4]): kid_root = dp; break
csv_cols = {}
for dp, _, fs in os.walk(KIDNEY_ROOT):
    for f in fs:
        if f.lower().endswith(".csv"):
            with open(os.path.join(dp, f), errors="ignore") as fh: csv_cols[f] = fh.readline().strip()
patient_cols = [c for c in csv_cols.values() if "patient" in c.lower()]
print("Kidney CSV headers:", csv_cols, "| patient column found:", bool(patient_cols))
kid_all = cap(folder_samples(kid_root, "kidney"))
# Union-find can chain clusters together; lower the threshold until no cluster holds >10% of images
for thr in (KIDNEY_GROUP_HAMMING, 6, 4, 2, 0):
    groups = cluster_groups([p for p, _ in kid_all], thr)
    sizes = np.bincount(np.unique(groups, return_inverse=True)[1])
    if sizes.max() <= max(0.10 * len(kid_all), 1) and len(sizes) >= 10: break
    print(f"  threshold {thr}: largest cluster {sizes.max()} images / {len(sizes)} clusters — trying lower")
KIDNEY_GROUP_HAMMING = thr
n_groups = len(set(groups))
sgkf = StratifiedGroupKFold(n_splits=10, shuffle=True, random_state=SEED)
folds = list(sgkf.split(np.zeros(len(kid_all)), [y for _, y in kid_all], groups))
test_idx, val_idx = set(folds[0][1]), set(folds[1][1])
SPLITS["kidney"] = {
    "train": [s for i, s in enumerate(kid_all) if i not in test_idx and i not in val_idx],
    "val":   [kid_all[i] for i in sorted(val_idx)],
    "test":  [kid_all[i] for i in sorted(test_idx)],
}
SPLIT_NOTES["kidney"] = {"csv_headers": csv_cols, "patient_id_column_found": bool(patient_cols),
                         "split": f"StratifiedGroupKFold over {n_groups} near-duplicate clusters (dHash ≤ {KIDNEY_GROUP_HAMMING} bits); "
                                  "approximate patient-level split because the dataset has no patient IDs",
                         "images": len(kid_all), "groups": n_groups}

COUNTS = {t: {s: {BACKEND_CLASSES[t][c]: sum(1 for _, y in v if y == c) for c in range(len(BACKEND_CLASSES[t]))}
              for s, v in sp.items()} for t, sp in SPLITS.items()}
for t, sp in SPLITS.items():
    for s, v in sp.items():
        with open(f"{OUT}/splits/{t}_{s}.txt", "w") as f:
            f.writelines(f"{os.path.relpath(p, INPUT_ROOT) if p.startswith(INPUT_ROOT) else p}\t{BACKEND_CLASSES[t][y]}\n" for p, y in v)
json.dump({"counts": COUNTS, "notes": SPLIT_NOTES}, open(f"{OUT}/dataset_counts.json", "w"), indent=2, default=str)
print(json.dumps(COUNTS, indent=1)); print(json.dumps(SPLIT_NOTES, indent=1, default=str))

# %%
# ── Data pipeline + models ──
MEAN, STD = [0.485, 0.456, 0.406], [0.229, 0.224, 0.225]
train_tf = transforms.Compose([
    transforms.Grayscale(num_output_channels=3),
    transforms.RandomResizedCrop(224, scale=(0.8, 1.0)),
    transforms.RandomHorizontalFlip(), transforms.RandomRotation(7),
    transforms.ColorJitter(brightness=0.35, contrast=0.30), transforms.RandomAutocontrast(p=0.3),
    transforms.ToTensor(), transforms.Normalize(MEAN, STD)])
eval_tf = transforms.Compose([
    transforms.Grayscale(num_output_channels=3), transforms.Resize((224, 224)),
    transforms.ToTensor(), transforms.Normalize(MEAN, STD)])

class ListDS(Dataset):
    def __init__(self, items, tf): self.items, self.tf = items, tf
    def __len__(self): return len(self.items)
    def __getitem__(self, i):
        p, y = self.items[i]
        try:
            with Image.open(p) as im: img = im.convert("RGB")
        except Exception:
            img = Image.new("RGB", (224, 224))
        return self.tf(img), y

def loader(items, train):
    return DataLoader(ListDS(items, train_tf if train else eval_tf), batch_size=BATCH, shuffle=train,
                      num_workers=WORKERS, pin_memory=DEVICE.type == "cuda")

def build(arch, n, mode="full"):
    if arch == "resnet50":
        m = models.resnet50(weights=models.ResNet50_Weights.IMAGENET1K_V2 if PRETRAINED else None)
        m.fc = nn.Linear(m.fc.in_features, n); head = list(m.fc.parameters())
        partial = list(m.layer4.parameters())
    elif arch == "efficientnet_b0":
        m = models.efficientnet_b0(weights=models.EfficientNet_B0_Weights.IMAGENET1K_V1 if PRETRAINED else None)
        m.classifier[1] = nn.Linear(m.classifier[1].in_features, n); head = list(m.classifier.parameters())
        partial = list(m.features[-3:].parameters())
    else:
        raise ValueError(arch)
    head_ids = {id(p) for p in head}; partial_ids = {id(p) for p in partial}
    for p in m.parameters():
        p.requires_grad = mode == "full" or id(p) in head_ids or (mode == "partial" and id(p) in partial_ids)
    backbone = [p for p in m.parameters() if p.requires_grad and id(p) not in head_ids]
    groups = [{"params": head, "lr": LR_HEAD}]
    if backbone: groups.append({"params": backbone, "lr": LR_BACKBONE})
    return m, groups

# %%
# ── Train / evaluate helpers ──
from sklearn.metrics import confusion_matrix, f1_score, roc_auc_score

def predict_logits(m, items, tta=False):
    m.eval(); out = []
    with torch.no_grad(), torch.autocast(DEVICE.type, enabled=DEVICE.type == "cuda"):
        for x, _ in loader(items, False):
            x = x.to(DEVICE)
            lg = m(x)
            if tta: lg = (lg + m(torch.flip(x, [3])) + m(torch.flip(x, [2, 3]))) / 3
            out.append(lg.float().cpu())
    return torch.cat(out).numpy().astype(np.float64)

def softmax(z, T=1.0):
    z = z / T; z = z - z.max(1, keepdims=True); e = np.exp(z); return e / e.sum(1, keepdims=True)

def ece(probs, y, bins=15):
    conf, pred = probs.max(1), probs.argmax(1); e = 0.0
    for lo, hi in zip(np.linspace(0, 1, bins + 1)[:-1], np.linspace(0, 1, bins + 1)[1:]):
        mm = (conf > lo) & (conf <= hi)
        if mm.any(): e += mm.mean() * abs((pred[mm] == y[mm]).mean() - conf[mm].mean())
    return float(e)

def metrics_from(task, logits, y, T=1.0):
    cls = BACKEND_CLASSES[task]; k = len(cls); p = softmax(logits, T); pred = p.argmax(1)
    cm = confusion_matrix(y, pred, labels=list(range(k))); n = len(y); per = {}
    for c in range(k):
        tp = cm[c, c]; fn = cm[c].sum() - tp; fp = cm[:, c].sum() - tp; tn = n - tp - fn - fp
        try: auc = float(roc_auc_score((y == c).astype(int), p[:, c]))
        except ValueError: auc = None
        per[cls[c]] = {"support": int(tp + fn), "sensitivity": float(tp / max(tp + fn, 1)),
                       "specificity": float(tn / max(tn + fp, 1)),
                       "f1": float(f1_score(y == c, pred == c, zero_division=0)), "auc": auc}
    return {"n": int(n), "accuracy": float((pred == y).mean()),
            "macro_f1": float(f1_score(y, pred, average="macro", zero_division=0)),
            "macro_sensitivity": float(np.mean([v["sensitivity"] for v in per.values()])),
            "macro_specificity": float(np.mean([v["specificity"] for v in per.values()])),
            "per_class": per, "confusion_matrix": cm.tolist(), "ece": ece(p, y), "temperature": T}

def fit_temperature(logits, y):
    lt = torch.zeros(1, requires_grad=True)              # T = exp(lt) > 0, no floor
    z = torch.tensor(logits, dtype=torch.float32); t = torch.tensor(y)
    opt = torch.optim.LBFGS([lt], lr=0.1, max_iter=100)
    def closure():
        opt.zero_grad(); loss = nn.functional.cross_entropy(z / lt.exp(), t); loss.backward(); return loss
    opt.step(closure); return float(lt.exp().item())

def train_model(task, arch="resnet50", mode="full", epochs=EPOCHS, tag=None):
    seed_all(); sp = SPLITS[task]; n = len(BACKEND_CLASSES[task])
    m, groups = build(arch, n, mode); m = m.to(DEVICE)
    counts = np.bincount([y for _, y in sp["train"]], minlength=n).astype(float)
    w = torch.tensor(counts.sum() / np.maximum(counts, 1) / n, dtype=torch.float32, device=DEVICE)
    crit = nn.CrossEntropyLoss(weight=w, label_smoothing=LABEL_SMOOTHING)
    opt = torch.optim.AdamW(groups, weight_decay=1e-4)
    sched = torch.optim.lr_scheduler.CosineAnnealingLR(opt, T_max=max(epochs, 1))
    scaler = torch.cuda.amp.GradScaler(enabled=DEVICE.type == "cuda")
    yv = np.array([y for _, y in sp["val"]]); best, best_state, bad, hist = -1, None, 0, []
    for ep in range(1, epochs + 1):
        m.train(); tl = tn = 0; t0 = time.time()
        for x, yb in loader(sp["train"], True):
            x, yb = x.to(DEVICE), yb.to(DEVICE); opt.zero_grad()
            with torch.autocast(DEVICE.type, enabled=DEVICE.type == "cuda"):
                loss = crit(m(x), yb)
            scaler.scale(loss).backward(); scaler.step(opt); scaler.update()
            tl += loss.item() * len(yb); tn += len(yb)
        sched.step()
        vm = metrics_from(task, predict_logits(m, sp["val"]), yv)
        hist.append({"epoch": ep, "train_loss": tl / max(tn, 1), "val_acc": vm["accuracy"], "val_macro_f1": vm["macro_f1"]})
        print(f"  [{tag or task}] ep {ep}/{epochs} loss {tl/max(tn,1):.4f} val_acc {vm['accuracy']:.4f} val_f1 {vm['macro_f1']:.4f} ({time.time()-t0:.0f}s)")
        if vm["macro_f1"] > best:
            best, bad = vm["macro_f1"], 0
            best_state = {k: v.detach().cpu().clone() for k, v in m.state_dict().items()}
        else:
            bad += 1
            if bad >= 4: print("  early stop"); break
    m.load_state_dict(best_state); m.eval()
    return m, hist

def time_per_image(m, reps=30):
    x = torch.randn(1, 3, 224, 224)
    res = {}
    mc = m.to("cpu").eval()
    with torch.no_grad():
        for _ in range(3): mc(x)
        t = time.time()
        for _ in range(reps): mc(x)
        res["cpu_ms_per_image"] = 1000 * (time.time() - t) / reps
    m.to(DEVICE)
    if DEVICE.type == "cuda":
        xb = torch.randn(64, 3, 224, 224, device=DEVICE)
        with torch.no_grad(), torch.autocast("cuda"):
            m(xb); torch.cuda.synchronize(); t = time.time()
            for _ in range(5): m(xb)
            torch.cuda.synchronize()
        res["gpu_ms_per_image_batch64"] = 1000 * (time.time() - t) / (5 * 64)
    return res

# %%
# ── 1) Fracture ablation: frozen vs partial vs full ResNet50, and EfficientNet-B0 (#55–#60) ──
ABLATION = {}
if RUN_ABLATION:
    yt = np.array([y for _, y in SPLITS["fracture"]["test"]])
    for arch, mode in (("resnet50", "frozen"), ("resnet50", "partial"), ("efficientnet_b0", "full")):
        tag = f"{arch}_{mode}"
        m, h = train_model("fracture", arch, mode, ABL_EPOCHS, tag)
        tm = metrics_from("fracture", predict_logits(m, SPLITS["fracture"]["test"]), yt)
        ABLATION[tag] = {"test": tm, "epochs_run": len(h), "trainable_params": sum(p.numel() for p in m.parameters() if p.requires_grad),
                         **time_per_image(m)}
        del m; torch.cuda.empty_cache()

# %%
# ── 2) Production models: ResNet50 full fine-tune with all fixes ──
PROD = {}
for task in ("fracture", "brain", "kidney"):
    m, hist = train_model(task, "resnet50", "full", EPOCHS, f"{task}_resnet50_full")
    sp = SPLITS[task]; yv = np.array([y for _, y in sp["val"]]); yt = np.array([y for _, y in sp["test"]])
    lv, lt = predict_logits(m, sp["val"]), predict_logits(m, sp["test"])
    T = fit_temperature(lv, yv)
    r = {"hist": hist, "T": T,
         "val": metrics_from(task, lv, yv), "test": metrics_from(task, lt, yt),
         "test_calibrated": metrics_from(task, lt, yt, T)}
    if task == "fracture":
        r["test_tta"] = metrics_from(task, predict_logits(m, sp["test"], tta=True), yt)
        if RUN_ABLATION:
            ABLATION["resnet50_full"] = {"test": r["test"], "epochs_run": len(hist),
                                         "trainable_params": sum(p.numel() for p in m.parameters()), **time_per_image(m)}
    torch.save(m.state_dict(), f"{OUT}/{task}_model.pth")
    np.save(f"{OUT}/{task}_fc.npy", m.fc.weight.detach().cpu().numpy().astype(np.float32))
    PROD[task] = r
    print(f"✅ {task}: test acc {r['test']['accuracy']:.4f} | macro F1 {r['test']['macro_f1']:.4f} | "
          f"T={T:.3f} | ECE {r['test']['ece']:.4f} → {r['test_calibrated']['ece']:.4f}")
    del m; torch.cuda.empty_cache()

# %%
# ── 3) Scan-type gate retrained with real photos + real out-of-domain scans (#65) ──
import base64
CNN_SIZE, CNN_CLASSES = 128, ["xray", "mri", "ct", "photo", "other"]
class GateDS(Dataset):
    def __init__(self, items, train): self.items, self.train = items, train
    def __len__(self): return len(self.items)
    def __getitem__(self, i):
        p, c = self.items[i]
        if p is None: im = synthetic_doc()
        else:
            try:
                with Image.open(p) as f: im = f.convert("L")
            except Exception:
                im = Image.new("L", (CNN_SIZE, CNN_SIZE))
        a = (np.asarray(im.resize((CNN_SIZE, CNN_SIZE), Image.BILINEAR), np.float32) / 255.0 - 0.5) / 0.5
        if self.train:
            if random.random() < 0.5: a = a[:, ::-1]
            a = a + random.uniform(-0.08, 0.08)
        return torch.from_numpy(np.ascontiguousarray(a[None])), c
def synthetic_doc():
    W, H = random.randint(200, 800), random.randint(200, 800); bg = random.choice([248, 252, 255])
    im = Image.new("L", (W, H), bg); d = ImageDraw.Draw(im)
    for _ in range(random.randint(3, 15)):
        x1, y1 = random.randint(0, W - 10), random.randint(0, H - 10); c = random.randint(0, 120)
        d.rectangle([x1, y1, x1 + random.randint(10, W // 2), y1 + random.randint(10, H // 2)], outline=c, width=2)
        d.text((x1, y1), "Lorem ipsum " * random.randint(1, 4), fill=c)
    return im
class GateCNN(nn.Module):
    # Wider than before (16/32/64) — backend numpy inference reads shapes from the weights file
    def __init__(self, n=5):
        super().__init__()
        self.conv1 = nn.Conv2d(1, 16, 3, stride=2); self.conv2 = nn.Conv2d(16, 32, 3, stride=2)
        self.conv3 = nn.Conv2d(32, 64, 3, stride=2); self.fc = nn.Linear(64, n)
    def forward(self, x):
        x = torch.relu(self.conv1(x)); x = torch.relu(self.conv2(x)); x = torch.relu(self.conv3(x))
        return self.fc(x.mean(dim=(2, 3)))

GCAP = 30 if FAST_TEST else 3000
gate_paths = {
    "xray": [p for p, _ in SPLITS["fracture"]["train"]][:GCAP],
    "mri":  [p for p, _ in SPLITS["brain"]["train"]][:GCAP],
    "ct":   [p for p, _ in SPLITS["kidney"]["train"]][:GCAP],
    "photo": [], "other": [None] * (GCAP // 3),
}
for name, (cls, _) in OOD_SOURCES.items():
    ps = seeded_paths(OOD_ROOTS.get(name))[OOD_EVAL_RESERVED:]   # never the images the eval notebook uses
    gate_paths[cls] += ps[: (GCAP if cls == "photo" else GCAP // 3)]
items = []
mn = max(1, min(len(v) for v in gate_paths.values() if v))
for ci, c in enumerate(CNN_CLASSES):
    ps = gate_paths[c][:]; random.Random(SEED).shuffle(ps)
    items += [(p, ci) for p in ps[:mn]]
random.Random(SEED).shuffle(items)
GATE_INFO = {"per_class": mn, "sources": {k: len(v) for k, v in gate_paths.items()}}
print("Gate training:", GATE_INFO)
if all(gate_paths[c] for c in CNN_CLASSES):
    cut = int(0.9 * len(items))
    gdl = DataLoader(GateDS(items[:cut], True), batch_size=64, shuffle=True, num_workers=WORKERS)
    gvl = DataLoader(GateDS(items[cut:], False), batch_size=128, num_workers=WORKERS)
    g = GateCNN().to(DEVICE); go = torch.optim.AdamW(g.parameters(), lr=2e-3, weight_decay=1e-4)
    for ep in range(1, (2 if FAST_TEST else 12) + 1):
        g.train()
        for x, y in gdl:
            x, y = x.to(DEVICE), y.to(DEVICE); go.zero_grad()
            loss = nn.functional.cross_entropy(g(x), y); loss.backward(); go.step()
        g.eval(); c = t = 0
        with torch.no_grad():
            for x, y in gvl: c += (g(x.to(DEVICE)).argmax(1).cpu() == y).sum().item(); t += len(y)
        print(f"  gate ep {ep} val_acc {c/max(t,1):.4f}")
    GATE_INFO["val_acc"] = c / max(t, 1)
    doc = {k: {"shape": list(v.shape), "data": base64.b64encode(v.detach().cpu().numpy().astype(np.float32).tobytes()).decode()}
           for k, v in g.state_dict().items()}
    json.dump(doc, open(f"{OUT}/modality_cnn.json", "w"))
    print("✅ modality_cnn.json saved")
else:
    print("⚠️ Gate not retrained — some classes have no images:", {k: len(v) for k, v in gate_paths.items()})

# %%
# ── 4) ONNX export + int8 quantization (same format the backend loads) ──
subprocess.run([sys.executable, "-m", "pip", "install", "-q", "onnxruntime==1.24.4", "onnx==1.16.2", "ml_dtypes"], check=False)
import onnx, onnxruntime as ort
from onnxruntime.quantization import quantize_dynamic, QuantType
INT8_CHECK = {}
for task in ("fracture", "brain", "kidney"):
    n = len(BACKEND_CLASSES[task]); m = models.resnet50(weights=None); m.fc = nn.Linear(2048, n)
    m.load_state_dict(torch.load(f"{OUT}/{task}_model.pth", map_location="cpu")); m.eval()
    dummy = torch.randn(1, 3, 224, 224); fp = f"{OUT}/{task}_model.onnx"; q = f"{OUT}/{task}_model_int8.onnx"
    kw = dict(input_names=["input"], output_names=["logits"], dynamic_axes={"input": {0: "batch"}, "logits": {0: "batch"}},
              opset_version=13, do_constant_folding=False)
    try: torch.onnx.export(m, dummy, fp, dynamo=False, **kw)
    except TypeError: torch.onnx.export(m, dummy, fp, **kw)
    try: quantize_dynamic(fp, q, weight_type=QuantType.QInt8, per_channel=True)
    except TypeError: quantize_dynamic(fp, q, weight_type=QuantType.QInt8)
    # int8 vs fp32 on the test set (#28)
    sq = ort.InferenceSession(q, providers=["CPUExecutionProvider"]); sf = ort.InferenceSession(fp, providers=["CPUExecutionProvider"])
    yt = np.array([y for _, y in SPLITS[task]["test"]]); lq, lf = [], []
    for x, _ in loader(SPLITS[task]["test"], False):
        xa = x.numpy(); lq.append(sq.run(None, {"input": xa})[0]); lf.append(sf.run(None, {"input": xa})[0])
    lq, lf = np.concatenate(lq).astype(np.float64), np.concatenate(lf).astype(np.float64)
    INT8_CHECK[task] = {"fp32_onnx": metrics_from(task, lf, yt)["accuracy"], "int8_onnx": metrics_from(task, lq, yt)["accuracy"],
                        "prediction_agreement": float((lq.argmax(1) == lf.argmax(1)).mean())}
    print(task, INT8_CHECK[task])

# %%
# ── 5) Metrics files (backend /metrics format + test metrics), temperature.json, tables, package ──
for task, r in PROD.items():
    v, t = r["val"], r["test"]; cls = BACKEND_CLASSES[task]
    out = {"model": task, "architecture": "resnet50", "classes": cls,
           # validation-set fields (shown in Model Lab as "validation")
           "accuracy": round(v["accuracy"], 4), "best_val_accuracy": round(max(h["val_acc"] for h in r["hist"]), 4),
           "per_class_f1": {c: round(v["per_class"][c]["f1"], 4) for c in cls},
           "per_class_f1_by_index": [round(v["per_class"][c]["f1"], 4) for c in cls],
           "macro_f1": round(v["macro_f1"], 4), "confusion_matrix": v["confusion_matrix"],
           # held-out test fields
           "test_accuracy": round(t["accuracy"], 4), "test_size": t["n"], "test_macro_f1": round(t["macro_f1"], 4),
           "test_per_class": t["per_class"], "test_confusion_matrix": t["confusion_matrix"],
           "test_ece_T1": round(t["ece"], 4), "test_ece_calibrated": round(r["test_calibrated"]["ece"], 4),
           "temperature": round(r["T"], 4), "epochs_run": len(r["hist"]), "history": r["hist"],
           "int8_check": INT8_CHECK.get(task),
           "trained_with": "class weights, no label smoothing, discriminative LR (1e-4 backbone / 1e-3 head), "
                           "augmentation, early stopping on val macro-F1, train/test near-duplicates removed"}
    if task == "fracture" and "test_tta" in r:
        out["test_accuracy_tta"] = round(r["test_tta"]["accuracy"], 4)
    json.dump(out, open(f"{OUT}/metrics/{task}.json", "w"), indent=2)
json.dump({t: {"temperature": round(PROD[t]["T"], 4)} for t in PROD}, open(f"{OUT}/temperature.json", "w"), indent=2)

def pc(x): return f"{100*x:.1f}"
L = ["# MedAI v3 — retraining results\n", "## Test set (ResNet50, full fine-tune, fp32)\n",
     "| Model | Test n | Accuracy % | Macro sens % | Macro spec % | Macro F1 % | ECE T=1 | ECE calibrated (T) |", "|---|---|---|---|---|---|---|---|"]
for t, r in PROD.items():
    m = r["test"]
    L.append(f"| {t} | {m['n']} | {pc(m['accuracy'])} | {pc(m['macro_sensitivity'])} | {pc(m['macro_specificity'])} | {pc(m['macro_f1'])} | {m['ece']:.3f} | {r['test_calibrated']['ece']:.3f} (T={r['T']:.2f}) |")
L += ["\n## Per class (test)\n", "| Model | Class | n | Sensitivity % | Specificity % | F1 % | AUC |", "|---|---|---|---|---|---|---|"]
for t, r in PROD.items():
    for c, v in r["test"]["per_class"].items():
        L.append(f"| {t} | {c} | {v['support']} | {pc(v['sensitivity'])} | {pc(v['specificity'])} | {pc(v['f1'])} | {v['auc'] if v['auc'] is None else round(v['auc'],3)} |")
if "test_tta" in PROD.get("fracture", {}):
    L += [f"\n**Fracture TTA:** accuracy {pc(PROD['fracture']['test']['accuracy'])}% without → {pc(PROD['fracture']['test_tta']['accuracy'])}% with TTA."]
if ABLATION:
    L += ["\n## Fracture ablation (#58, #60)\n", "| Variant | Trainable params | Epochs | Accuracy % | Sensitivity (Fractured) % | Specificity (Fractured) % | Macro F1 % | CPU ms/img | GPU ms/img |",
          "|---|---|---|---|---|---|---|---|---|"]
    for k in ("resnet50_frozen", "resnet50_partial", "resnet50_full", "efficientnet_b0_full"):
        if k not in ABLATION: continue
        a = ABLATION[k]; fr = a["test"]["per_class"]["Fractured"]
        L.append(f"| {k} | {a['trainable_params']:,} | {a['epochs_run']} | {pc(a['test']['accuracy'])} | {pc(fr['sensitivity'])} | {pc(fr['specificity'])} | "
                 f"{pc(a['test']['macro_f1'])} | {a.get('cpu_ms_per_image', 0):.0f} | {a.get('gpu_ms_per_image_batch64', float('nan')):.2f} |")
L += ["\n## int8 vs fp32 (ONNX, test set)\n", "| Model | fp32 acc % | int8 acc % | Prediction agreement % |", "|---|---|---|---|"]
for t, v in INT8_CHECK.items():
    L.append(f"| {t} | {pc(v['fp32_onnx'])} | {pc(v['int8_onnx'])} | {pc(v['prediction_agreement'])} |")
L += ["\n## Data\n", "```", json.dumps({"counts": COUNTS, "notes": SPLIT_NOTES, "gate": GATE_INFO}, indent=1, default=str), "```"]
open(f"{OUT}/results.md", "w").write("\n".join(L))
json.dump({"ablation": ABLATION, "int8_check": INT8_CHECK, "gate": GATE_INFO, "notes": SPLIT_NOTES,
           "config": {"epochs": EPOCHS, "abl_epochs": ABL_EPOCHS, "lr_backbone": LR_BACKBONE, "lr_head": LR_HEAD,
                      "label_smoothing": LABEL_SMOOTHING, "dedup_hamming": DEDUP_HAMMING, "kidney_group_hamming": KIDNEY_GROUP_HAMMING,
                      "fast_test": FAST_TEST}},
          open(f"{OUT}/retrain_manifest.json", "w"), indent=2, default=str)
zp = os.path.join(WORK, "medai_v3_package.zip")
with zipfile.ZipFile(zp, "w", zipfile.ZIP_DEFLATED) as z:
    for root, _, fs in os.walk(OUT):
        for f in fs: z.write(os.path.join(root, f), os.path.relpath(os.path.join(root, f), OUT))
print("\n".join(L[:20])); print(f"\n📦 {zp} ({os.path.getsize(zp)/1e6:.0f} MB)")
