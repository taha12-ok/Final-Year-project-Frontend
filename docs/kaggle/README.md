# Kaggle notebooks

| Notebook | What it does | Time (GPU T4) |
|---|---|---|
| `MedAI_Evaluation.ipynb` | Evaluates models **without retraining**: per-class test sensitivity / specificity / AUC with 95% CIs, confusion matrices, int8 vs fp32, fracture TTA on/off, calibration (ECE) at T=1 vs learned T, train/test duplicate check, out-of-domain test (chest X-ray, skin, fundus, mammogram, photos, noise, wrong-modality scans) through the real gate, max-softmax OOD thresholds, CAM heatmaps on correct + wrong cases, one-page `evaluation_table.md` | ~25–40 min |
| `MedAI_Retraining_v3.ipynb` | Retrains with the audit fixes: MURA normals only, no label smoothing, discriminative LR, duplicate removal, approximate patient-level kidney split, fracture ablation (frozen / partial / full ResNet50 + EfficientNet-B0), TTA check, retrained scan-type gate with real photos and real out-of-domain scans, ONNX + int8 export with int8-vs-fp32 check | ~1.5–2.5 h |
| `MedAI_Retraining.ipynb` | Old v2 training notebook (kept for history) | — |

## Step 1 — evaluate the deployed models (do this first)

1. kaggle.com → **Create → New Notebook → File → Import Notebook** → upload `MedAI_Evaluation.ipynb`
2. Right panel: **Accelerator → GPU T4**, **Internet → On**
3. **Run All**
4. **Save Version → Save & Run All (Commit)**, then download `medai_eval.zip` from **Output**

You get `evaluation_table.md` (the one-page table for the supervisor), `ood_summary.md`, confusion matrices, reliability diagrams and CAM grids — these are the "before" numbers.

## Step 2 — retrain with the fixes

1. Import `MedAI_Retraining_v3.ipynb` the same way, **GPU T4 x2**, **Internet → On**
2. **Save Version → Save & Run All (Commit)** (it runs for 1.5–2.5 h; you can close the tab)
3. Download `medai_v3_package.zip` from Output — `results.md` inside has the ablation table and the new test metrics

## Step 3 — evaluate the retrained models ("after")

1. Open the evaluation notebook again → **Add Input → Your Work → Notebook Output Files** → pick the retraining notebook's output
2. Run All. The notebook sees `retrain_manifest.json` and evaluates the new models instead of the deployed ones
3. Compare the two `evaluation_table.md` files — that is the before/after table

## Step 4 — deploy (only if the "after" numbers are better)

Copy from `medai_v3_package.zip` into the backend repo root: `*_model_int8.onnx`, `*_model.onnx`, `*_fc.npy`, `temperature.json`, `modality_cnn.json`, and `metrics/*.json`.
Then in Back4App set `CALIBRATION_MODE=learned` (the new temperatures are fitted without label smoothing), and if the "after" OOD table shows few in-domain false rejections in the `Rejected w/o gray exemption` column, set `GATE_GRAYSCALE_EXEMPT=0`.

## Editing

The notebooks are generated from `src/*.py` (cells split on `# %%`):
`python src/to_ipynb.py src/medai_evaluation.py MedAI_Evaluation.ipynb`.
Both scripts also run outside Kaggle for a smoke test: `MEDAI_INPUT_ROOT=... MEDAI_WORK=... MEDAI_FAST=1` (retraining) or `MEDAI_QUICK=5` (evaluation).
