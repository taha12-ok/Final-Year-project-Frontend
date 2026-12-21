# MedAI Platform — AI-Powered Medical Screening (Final Year Project, SMIU)

AI-assisted medical image screening: **Fracture (X-ray) · Brain Tumor (MRI) · Kidney Disease (CT)** — with a modality gate, low-confidence ("inconclusive") flags, CAM heatmaps, PDF reports, a conversational AI Health Assistant (Roman Urdu + English), Find Care (hospitals + emergency numbers), medicine reminders, and a **Model Lab** dashboard.

> ⚠️ Screening aid only — **not** a medical diagnosis and not a registered medical device. Always consult a qualified doctor.

## Architecture

```
┌─────────────────────────┐  HTTPS  ┌───────────────────────────────┐      ┌──────────────┐
│  Frontend (Next.js 14)  │ ──────► │  Backend (FastAPI, Docker)    │ ───► │ Neon Postgres│
│  Vercel                 │         │  Back4App Containers          │      │ users, scans,│
│                         │         │                               │      │ chats, memory│
│  • Landing + UI         │         │  • Modality gate (small CNN)  │      └──────────────┘
│  • Analyze pages        │         │  • ResNet50 ×3 → ONNX int8    │
│  • AI Health Assistant  │         │    (onnxruntime, CPU)         │ ───► Groq API (LLM chat)
│  • Find Care, Medicines │         │  • CAM heatmap + PDF report   │ ───► OSM / Nominatim / OSRM
│  • Model Lab, Profile   │         │  • JWT auth, history, admin   │
│  • /api/contact (Gmail) │         │  • /metrics for the Lab       │
└─────────────────────────┘         └───────────────────────────────┘
```

Models are trained in PyTorch on Kaggle (`docs/kaggle/MedAI_Retraining.ipynb`), then exported to ONNX and dynamically quantized to int8 so they fit Back4App's 256 MB free tier.

## Features

- **3 screening models** — ResNet50 transfer learning, per-class probabilities, "inconclusive" flag below 60% confidence
- **Modality gate** — colour/noise rules + a small CNN reject obvious non-scans; a wrong-modality upload shows a warning (not a block)
- **CAM heatmap** — Class Activation Mapping (Grad-CAM equivalent for ResNet), coarse 7×7, not radiologist-validated
- **AI Health Assistant** — chat via the backend (Groq), keyword-based emergency triage independent of the LLM, remembered facts the user can view/delete
- **Model Lab (`/lab`)** — test accuracy, plus per-class F1 and confusion matrix on the validation set, from `/metrics/{model}`
- **PDF reports** — patient details, finding banner (incl. inconclusive state), heatmap
- **Accounts & history** — login required; each analysis (thumbnail, heatmap, result, patient name/age/gender) is saved to the user's history in Neon

## Privacy

The backend **does store data**: account details, scan thumbnails + heatmaps + results + patient name/age/gender, assistant chats and memories, medicine reminders and an activity log. Assistant messages are sent to Groq. See `/privacy` on the site. The platform is not "stateless".

## Getting started

```bash
# Frontend
npm install
cp .env.example .env.local   # set NEXT_PUBLIC_API_URL, Gmail vars
npm run dev                  # http://localhost:3000

# Backend (separate repo: Final-Year-project-Backend)
uvicorn main:app --port 8000
```

Environment variables (`.env.local`): see `.env.example`.

## Retraining (Kaggle, free GPU)

`docs/kaggle/MedAI_Retraining.ipynb` — run all cells on Kaggle GPU with the 3 datasets attached. Outputs: new `.pth` models, `metrics/*.json`, `temperature.json`, `modality_gate.json`, and a pass/fail report (targets: fracture ≥90%, brain ≥95%, kidney ≥90% test accuracy).

## Deployment

- **Frontend:** Vercel. Set `NEXT_PUBLIC_API_URL` to the Back4App backend URL (Settings → Environment Variables), then redeploy. If it is not set, `lib/api.ts` falls back to the current Back4App URL.
- **Backend:** Back4App Containers (Docker, `Dockerfile.free`). Database: Neon Postgres. Secrets (`DATABASE_URL`, `GROQ_API_KEY`, `JWT_SECRET`, admin credentials) must be set as environment variables, never in the Dockerfile.
- Older notes for Hugging Face Spaces: [`docs/DEPLOYMENT.md`](docs/DEPLOYMENT.md)

## Viva prep

[`docs/VIVA-QA.md`](docs/VIVA-QA.md) (needs updating to match the current code) — temperature scaling, OOD detection, Grad-CAM, class imbalance, architecture decisions — Roman Urdu explanations.
[`docs/SECURITY-NOW.md`](docs/SECURITY-NOW.md) — leaked-credentials rotation checklist.
