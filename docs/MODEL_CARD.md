# Model card

**Status: unvalidated.** No part of KiranaFlow AI has been checked against verified sales or repayment data from real stores.

## What decides the loan

A formula in `backend/sizing.py`, not a machine-learned model:

1. Revenue is the lower of (a) visible stock value × 30 ÷ turnover days and (b) monthly bank inflow, when a usable statement is given.
2. Net income is revenue × a margin set by store category.
3. The instalment is 40% of net income.
4. The loan is the present value of that instalment at the configured rate and tenure, reduced for a slow cash cycle and low trust, and capped when the location is not verified.

A credit officer sees every assumption and can correct it. In pilot mode (the default) nothing is auto-approved.

## Models used

| Model | Role | What it decides |
|---|---|---|
| `best.onnx` (YOLO) | Counts visible products | The stock value in the formula |
| SigLIP (`siglip_vision.onnx`) and `yolov8n.onnx` | Reject photos that are not a shop | Whether an application is assessed |
| `kirana_model.pkl` (XGBoost, 14 features) | Comparison estimate, recorded with each assessment | Nothing |

## Known limits

- **Stock value is a proxy.** Each detected item counts as a flat ₹120, and only items visible in 3–5 photos are counted. Expect revenue and loan figures well below a real shop's. The officer's correction exists for this.
- **The XGBoost model leans on location.** About 85% of its feature importance is footfall, which is why it decides nothing.
- **Training data is undocumented.** The repository does not record where the training data for `kirana_model.pkl` or `best.pt` came from, how much there was, or what it covers.
- **Detector accuracy is unmeasured.** Run `backend/scripts/evaluate_detector.py` on about 100 real shop photos.
- **Declared figures are not verified.** Inventory, receivable and payable days are typed in by the applicant.
- **Live capture is not proof.** A browser can be scripted.
- **The gatekeeper cannot tell whose shop it is.** A real photo of another shop passes. That is why approval needs a site visit by an officer, and why a lender should re-visit a random sample to check the officers.
- **Drawn and screen pictures are only partly covered.** In tests on 2026-12-25: all 13 drawings and illustrations were refused, and all 15 real shop photos accepted (7 of them Indian, from public image libraries). Photos of a screen were simulated from real shop photos: 10 of 15 were refused when the monitor was visible, and **none of 15 when the screen filled the frame**. Real screen photos and AI-generated images have not been tested.
- **The in-app camera can be faked.** A script that replaced the browser camera with saved pictures was accepted as an officer visit in testing. Only the officer's accountability and re-visits guard against this.
- **Fairness is unmeasured** across cities, store sizes or owners.

## Before relying on it

The tools for this are `/collect` and `backend/scripts/accuracy_report.py`.

Collect verified sales for real stores, keep a group of them out of all training, agree an accuracy target with the lender in advance, and compare the formula and XGBoost on the unseen stores.
