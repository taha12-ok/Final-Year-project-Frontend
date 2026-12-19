# Training tools

The live backend code is in the separate **Final-Year-project-Backend** repository.
The duplicate backend files that used to live here were out of date and have been removed.

Only the training / export helper scripts are kept here (their usage lines expect this path):

- `tools/build_medai_notebook.py` — generates `docs/kaggle/MedAI_Retraining.ipynb`
- `tools/run_kaggle_training.py` — pushes the notebook to Kaggle and downloads outputs
- `tools/export_onnx_local.py` — exports trained `.pth` models to ONNX
- `tools/test_onnx_engine.py`, `tools/test_discovery.py` — local checks
