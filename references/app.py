import streamlit as st
import pandas as pd
import numpy as np
import joblib
from PIL import Image
import cv2
import hashlib
import tempfile
import os
from datetime import datetime, timezone
from geo_utils import build_geo_feature_bundle
from fraud_engine import generate_image_fingerprint, check_for_duplicates, run_truth_layer
from metadata_auditor import verify_location
from ultralytics import YOLO
import shap
import matplotlib.pyplot as plt
from ocr_processor import process_payment_receipt
from io import BytesIO
from fusion_engine import assemble_underwriting_output
from logic_engine import calculate_ccc

try:
    import folium
    from streamlit_folium import st_folium
except Exception:
    folium = None
    st_folium = None


def calculate_net_income(revenue, category_mix):
    """Converts Revenue to Net Cash Flow based on PDF specifications"""
    margins = {
        "Staples-heavy": 0.055,
        "Balanced": 0.10,
        "FMCG-dominant": 0.15,
        "Specialist": 0.18
    }
    rate = margins.get(category_mix, 0.10)
    return revenue * rate


def check_fraud_flags(image, lat, lon):
    flags = []
    if lat == 0.0 or lon == 0.0:
        flags.append("INVALID_LOCATION: Store coordinates are at 0,0.")
    if image.size[0] < 150 or image.size[1] < 150:
        flags.append("LOW_RES_IMAGE: Possible fraud.")
    return flags


st.set_page_config(page_title="KiranaFlow AI", layout="wide")

@st.cache_resource
def load_model():
    return joblib.load("kirana_model.pkl")

model = load_model()


@st.cache_resource
def load_yolo_model():
    return YOLO("best.pt")


@st.cache_resource
def load_yolo_secondary_model():
    return YOLO("last.pt")

st.sidebar.header("Store Assessment")
default_lat = float(st.session_state.get("selected_lat", 18.5204))
default_lon = float(st.session_state.get("selected_lon", 73.8567))

if folium is not None and st_folium is not None:
    st.sidebar.markdown("Select Store Location")
    m = folium.Map(location=[default_lat, default_lon], zoom_start=14)
    folium.Marker([default_lat, default_lon], tooltip="Current selection").add_to(m)
    map_state = st_folium(m, key="store_location_map", height=260, width=280)
    clicked = map_state.get("last_clicked") if isinstance(map_state, dict) else None
    if clicked and "lat" in clicked and "lng" in clicked:
        st.session_state["selected_lat"] = float(clicked["lat"])
        st.session_state["selected_lon"] = float(clicked["lng"])
        default_lat = float(clicked["lat"])
        default_lon = float(clicked["lng"])
else:
    st.sidebar.info("Interactive map unavailable. Install folium and streamlit-folium.")

lat = st.sidebar.number_input("Latitude", value=default_lat, format="%.6f")
lon = st.sidebar.number_input("Longitude", value=default_lon, format="%.6f")
st.session_state["selected_lat"] = float(lat)
st.session_state["selected_lon"] = float(lon)
store_city = st.sidebar.text_input("City (for census proxy)", value="Pune")
store_address_text = st.sidebar.text_input("Store Address (optional)", value="")

effective_lat = float(lat)
effective_lon = float(lon)

cat_mix = st.sidebar.selectbox("Category Mix", ["Staples-heavy", "Balanced", "FMCG-dominant", "Specialist"])
uploaded_files = st.sidebar.file_uploader("Store Images (3-5)", type=["jpg", "jpeg", "png"], accept_multiple_files=True)
supplier_bill_file = st.sidebar.file_uploader("Supplier Bill (Optional)", type=["jpg", "jpeg", "png"])
supplier_payment_receipt_file = st.sidebar.file_uploader("Supplier Payment Receipt (Optional)", type=["jpg", "jpeg", "png"])
shop_video_file = st.sidebar.file_uploader("1-minute Shop Video (Optional)", type=["mp4", "mov", "avi", "mkv"])

st.sidebar.markdown("### Working Capital (CCC)")
inventory_days = st.sidebar.number_input("Inventory Days", value=15.0, min_value=0.0, step=1.0)
receivable_days = st.sidebar.number_input("Receivable Days", value=3.0, min_value=0.0, step=1.0)
payable_days = st.sidebar.number_input("Payable Days", value=10.0, min_value=0.0, step=1.0)


def _safe_remove(path: str) -> None:
    if not path:
        return
    try:
        if os.path.exists(path):
            os.remove(path)
    except PermissionError:
        pass
    except OSError:
        pass


def _write_temp_file(file_bytes: bytes, suffix: str) -> str | None:
    try:
        with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
            tmp.write(file_bytes)
            return tmp.name
    except Exception:
        return None


def _safe_div(numerator: float, denominator: float, default: float = 0.0) -> float:
    try:
        denom = float(denominator)
        if denom == 0.0:
            return float(default)
        return float(numerator) / denom
    except Exception:
        return float(default)


def _filename_suspicious_source(name: str) -> bool:
    lower = (name or "").lower()
    return ("screenshot" in lower) or ("download" in lower) or ("downloads" in lower)


def _extract_exif_datetime_taken(image_path: str):
    try:
        with Image.open(image_path) as im:
            exif = im.getexif()
            if not exif:
                return None
            dt = exif.get(36867) or exif.get(306)
            if not dt:
                return None
            parsed = datetime.strptime(str(dt), "%Y:%m:%d %H:%M:%S")
            return parsed.replace(tzinfo=timezone.utc)
    except Exception:
        return None


def _has_any_exif(image_path: str) -> bool:
    try:
        with Image.open(image_path) as im:
            exif = im.getexif()
            if not exif:
                return False
            return len(exif.items()) > 0
    except Exception:
        return False


def _is_generic_filename(name: str) -> bool:
    lower = (name or "").strip().lower()
    return lower in {
        "image.jpg",
        "image.jpeg",
        "images.jpg",
        "images.jpeg",
        "img.jpg",
        "img.jpeg",
        "photo.jpg",
        "photo.jpeg",
    }


def _pdf_bytes(report_title: str, lines: list[str]) -> bytes:
    try:
        from fpdf import FPDF
    except Exception:
        return b""

    def _safe_pdf_text(value: str) -> str:
        text = str(value)
        text = text.replace("—", "-").replace("–", "-").replace("₹", "Rs ")
        text = text.replace("`", "")
        chunks = []
        for token in text.split(" "):
            if len(token) > 40:
                token = " ".join(token[i:i + 40] for i in range(0, len(token), 40))
            chunks.append(token)
        text = " ".join(chunks)
        return text.encode("latin-1", errors="ignore").decode("latin-1")

    pdf = FPDF()
    pdf.set_margins(10, 10, 10)
    pdf.set_auto_page_break(auto=True, margin=15)
    pdf.add_page()
    pdf.set_font("Helvetica", size=12)
    pdf.multi_cell(0, 8, _safe_pdf_text(report_title), new_x="LMARGIN", new_y="NEXT")
    pdf.ln(2)
    pdf.set_font("Helvetica", size=10)
    for line in lines:
        pdf.multi_cell(0, 6, _safe_pdf_text(line), new_x="LMARGIN", new_y="NEXT")
    return bytes(pdf.output(dest="S"))

security_summary = None
if uploaded_files:
    image_fingerprints = [hashlib.md5(file.getvalue()).hexdigest() for file in uploaded_files]
    location_signature = f"{effective_lat:.6f}:{effective_lon:.6f}"
    upload_group_hash = hashlib.md5(("|".join(image_fingerprints) + "|" + location_signature).encode("utf-8")).hexdigest()
    previous_upload_group_hash = st.session_state.get("last_upload_group_hash")

    if previous_upload_group_hash != upload_group_hash:
        per_image_security = []
        stale_evidence_count = 0
        suspicious_source_count = 0
        strict_duplicate_lock = False
        internet_scraped_lock = False
        location_mismatch_fraud = False
        for file in uploaded_files:
            image_bytes = file.getvalue()
            suffix = os.path.splitext(file.name)[1] or ".png"
            temp_image_path = _write_temp_file(image_bytes, suffix)
            if not temp_image_path:
                st.error(f"Error reading {file.name}: unable to create temporary file")
                per_image_security.append(
                    {
                        "file_name": file.name,
                        "duplicate_check": None,
                        "metadata_check": None,
                        "image_flags": [],
                    }
                )
                continue
            
            import time
            time.sleep(0.1)

            try:
                new_hash = generate_image_fingerprint(temp_image_path)
                duplicate_check = check_for_duplicates(new_hash)
                metadata_check = verify_location(temp_image_path, effective_lat, effective_lon)

                image_flags = []
                if _filename_suspicious_source(file.name):
                    image_flags.append("SUSPICIOUS_SOURCE")
                    suspicious_source_count += 1

                has_exif = _has_any_exif(temp_image_path)
                if (not has_exif) and _is_generic_filename(file.name):
                    image_flags.append("INTERNET_SCRAPED_EVIDENCE")
                    internet_scraped_lock = True

                exif_taken = _extract_exif_datetime_taken(temp_image_path)
                if exif_taken is not None:
                    age_hours = _safe_div((datetime.now(timezone.utc) - exif_taken).total_seconds(), 3600.0, 0.0)
                    if age_hours > 48.0:
                        image_flags.append("STALE_EVIDENCE")
                        stale_evidence_count += 1
                else:
                    pass

                dist_m = float((metadata_check or {}).get("distance_meters") or 0.0)
                if dist_m > 50_000:
                    image_flags.append("LOCATION_MISMATCH_FRAUD")
                    location_mismatch_fraud = True

                if duplicate_check and duplicate_check.get("is_duplicate") and duplicate_check.get("matched_hash"):
                    strict_duplicate_lock = True
            except Exception as e:
                st.error(f"Error reading {file.name}: {e}")
                new_hash, duplicate_check, metadata_check, image_flags = None, None, None, []
            finally:
                import gc
                gc.collect() 
                _safe_remove(temp_image_path)

            per_image_security.append(
                {
                    "file_name": file.name,
                    "duplicate_check": duplicate_check,
                    "metadata_check": metadata_check,
                    "image_flags": image_flags,
                }
            )

        has_duplicate_flag = any(
            item["duplicate_check"] and item["duplicate_check"].get("is_duplicate") for item in per_image_security
        )
        has_location_spoof_flag = any(
            "location_spoofing_attempt" in (item["metadata_check"] or {}).get("flags", []) for item in per_image_security
        )
        has_metadata_stripped_flag = any(
            "metadata_stripped_suspicious" in (item["metadata_check"] or {}).get("flags", []) for item in per_image_security
        )
        min_confidence = 1.0
        for item in per_image_security:
            if item["duplicate_check"] and item["duplicate_check"].get("is_duplicate"):
                min_confidence = min(min_confidence, 0.1)
            if item["metadata_check"]:
                min_confidence = min(min_confidence, item["metadata_check"].get("confidence", 1.0))
            if "INTERNET_SCRAPED_EVIDENCE" in (item.get("image_flags") or []):
                min_confidence = 0.0

        if internet_scraped_lock:
            min_confidence = 0.0

        security_summary = {
            "per_image": per_image_security,
            "has_duplicate_flag": has_duplicate_flag,
            "has_location_spoof_flag": has_location_spoof_flag,
            "has_metadata_stripped_flag": has_metadata_stripped_flag,
            "confidence": min_confidence,
            "strict_duplicate_lock": strict_duplicate_lock,
            "stale_evidence_count": stale_evidence_count,
            "suspicious_source_count": suspicious_source_count,
            "internet_scraped_lock": internet_scraped_lock,
            "location_mismatch_fraud": location_mismatch_fraud,
        }
        st.session_state["last_upload_group_hash"] = upload_group_hash
        st.session_state["security_summary"] = security_summary
    else:
        security_summary = st.session_state.get("security_summary")

    if security_summary:
        if security_summary["has_duplicate_flag"]:
            st.sidebar.error("Critical Fraud Flag: duplicate_evidence_detected")
            st.sidebar.write("System confidence adjusted to: 0.1")
        else:
            st.sidebar.success("No duplicate evidence found.")

        if security_summary["has_location_spoof_flag"]:
            st.sidebar.error("Fraud Flag: location_spoofing_attempt")
            st.sidebar.write("System confidence adjusted to: 0.2")
        elif security_summary["has_metadata_stripped_flag"]:
            st.sidebar.warning("Warning Flag: metadata_stripped_suspicious")
        else:
            st.sidebar.success("EXIF location checks passed for uploaded images.")

st.title("KiranaFlow AI: Economic Fusion Model")
st.markdown("---")

uploaded_count = len(uploaded_files) if uploaded_files else 0
can_process = 3 <= uploaded_count <= 5
if uploaded_count < 3:
    st.sidebar.warning(f"Upload {3 - uploaded_count} more image(s) to enable assessment.")
elif uploaded_count > 5:
    st.sidebar.error("Maximum 5 images allowed.")

if st.sidebar.button("Process Assessment", disabled=not can_process):
    if can_process:
        with st.spinner("Running YOLO + Geo + Truth-Layer fusion..."):
            try:
                yolo_model = load_yolo_model()
                yolo_secondary_model = load_yolo_secondary_model()
            except Exception as err:
                st.error(f"YOLO load failed. Ensure both 'best.pt' and 'last.pt' exist. Error: {err}")
                st.stop()

            total_detections = 0
            secondary_total_detections = 0
            shelf_density_scores = []
            unique_class_counts = []
            low_res_count = 0
            last_image_rgb = None
            review_required_flag = False
            video_analysis = {"status": "not_provided", "details": None}
            payment_reconciliation = {"status": "not_provided", "bill_date": None, "payment_date": None}
            staged_video_upload = False
            irrelevant_video_flag = False
            store_class_union = set()
            video_class_union = set()

            ref_w, ref_h = None, None
            if uploaded_files:
                try:
                    first_bytes = uploaded_files[0].getvalue()
                    first_arr = np.frombuffer(first_bytes, dtype=np.uint8)
                    first_bgr = cv2.imdecode(first_arr, cv2.IMREAD_COLOR)
                    if first_bgr is not None:
                        ref_h, ref_w = first_bgr.shape[:2]
                except Exception:
                    ref_w, ref_h = None, None

            if shop_video_file is not None:
                video_bytes = shop_video_file.getvalue()
                suffix = os.path.splitext(shop_video_file.name)[1] or ".mp4"
                video_path = _write_temp_file(video_bytes, suffix)
                if not video_path:
                    video_analysis = {"status": "error", "details": "Unable to create temporary video file."}
                    video_bytes = None
                if video_path:
                    try:
                        cap = cv2.VideoCapture(video_path)
                        frame_count = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
                        if frame_count <= 0:
                            video_analysis = {"status": "decode_failed", "details": "Could not read video frames."}
                        else:
                            target_idxs = [0, frame_count // 2, max(0, frame_count - 1)]
                            frame_stats = []
                            class_sets = []
                            for t in target_idxs:
                                cap.set(cv2.CAP_PROP_POS_FRAMES, int(t))
                                ok, frame_bgr = cap.read()
                                if not ok or frame_bgr is None:
                                    frame_stats.append({"idx": int(t), "ok": False})
                                    class_sets.append(set())
                                    continue
                                frame_rgb = cv2.cvtColor(frame_bgr, cv2.COLOR_BGR2RGB)
                                res = yolo_model.predict(source=frame_rgb, conf=0.4, verbose=False)[0]
                                boxes = res.boxes.xyxy.cpu().numpy() if res.boxes is not None else np.empty((0, 4))
                                cls = res.boxes.cls.cpu().numpy() if res.boxes is not None else np.empty((0,))
                                det = int(len(boxes))
                                if det == 0:
                                    irrelevant_video_flag = True
                                s = set([int(x) for x in cls.tolist()]) if det > 0 else set()
                                class_sets.append(s)
                                video_class_union |= s
                                frame_stats.append({"idx": int(t), "ok": True, "detections": det, "unique_classes": len(s)})

                                if ref_w and ref_h:
                                    vh, vw = frame_rgb.shape[:2]
                                    ref_aspect = _safe_div(float(ref_w), float(ref_h), 1.0)
                                    vid_aspect = _safe_div(float(vw), float(vh), ref_aspect)
                                    aspect_delta = _safe_div(abs(ref_aspect - vid_aspect), max(1e-6, ref_aspect), 0.0)
                                    res_delta = _safe_div(abs((ref_w * ref_h) - (vw * vh)), max(1.0, float(ref_w * ref_h)), 0.0)
                                    if aspect_delta > 0.25 or res_delta > 0.60:
                                        staged_video_upload = True

                            dets = [fs.get("detections", 0) for fs in frame_stats if fs.get("ok")]
                            if len(dets) >= 2:
                                max_det = max(dets) if dets else 0
                                min_det = min(dets) if dets else 0
                                det_gap = _safe_div(max_det - min_det, max(1, max_det), 1.0)
                            else:
                                det_gap = 1.0

                            def _jacc(a, b):
                                u = a | b
                                return _safe_div(len(a & b), len(u), 0.0) if u else 0.0

                            j1 = _jacc(class_sets[0], class_sets[1]) if len(class_sets) > 1 else 0.0
                            j2 = _jacc(class_sets[1], class_sets[2]) if len(class_sets) > 2 else 0.0
                            j3 = _jacc(class_sets[0], class_sets[2]) if len(class_sets) > 2 else 0.0
                            overlap = float(min(j1, j2, j3))

                            consistent = (det_gap <= 0.35) and (overlap >= 0.20)
                            video_analysis = {
                                "status": "ok_consistent" if consistent else "ok_inconsistent",
                                "details": {"frames": frame_stats, "det_gap": float(det_gap), "class_overlap": overlap},
                            }
                    except Exception as e:
                        video_analysis = {"status": "error", "details": str(e)}
                    finally:
                        try:
                            cap.release()
                        except Exception:
                            pass
                        _safe_remove(video_path)

            st.markdown("### Inventory Detection Audit")
            for idx, file in enumerate(uploaded_files, start=1):
                image_bytes = file.getvalue()
                file_array = np.frombuffer(image_bytes, dtype=np.uint8)
                image_bgr = cv2.imdecode(file_array, cv2.IMREAD_COLOR)
                if image_bgr is None:
                    st.error(f"Could not decode image: {file.name}. Skipping...")
                    continue
                image_rgb = cv2.cvtColor(image_bgr, cv2.COLOR_BGR2RGB)
                img_h, img_w = image_rgb.shape[:2]
                image_area = float(img_h * img_w)
                last_image_rgb = image_rgb

                if img_w < 150 or img_h < 150:
                    low_res_count += 1

                result = yolo_model.predict(source=image_rgb, conf=0.4, verbose=False)[0]
                secondary_result = yolo_secondary_model.predict(source=image_rgb, conf=0.4, verbose=False)[0]
                boxes = result.boxes.xyxy.cpu().numpy() if result.boxes is not None else np.empty((0, 4))
                classes = result.boxes.cls.cpu().numpy() if result.boxes is not None else np.empty((0,))
                secondary_boxes = (
                    secondary_result.boxes.xyxy.cpu().numpy()
                    if secondary_result.boxes is not None
                    else np.empty((0, 4))
                )

                detection_count = int(len(boxes))
                secondary_detection_count = int(len(secondary_boxes))
                total_detections += detection_count
                secondary_total_detections += secondary_detection_count
                if detection_count > 0:
                    store_class_union |= set([int(x) for x in classes.tolist()])
                unique_class_counts.append(len(set(classes.tolist())) if detection_count > 0 else 0)
                if detection_count > 0:
                    per_image_gap = _safe_div(abs(detection_count - secondary_detection_count), detection_count, 0.0)
                    if per_image_gap > 0.20:
                        review_required_flag = True

                bbox_area_sum = 0.0
                for x1, y1, x2, y2 in boxes:
                    bbox_area_sum += max(0.0, x2 - x1) * max(0.0, y2 - y1)
                density = min(1.0, _safe_div(bbox_area_sum, max(1.0, image_area), 0.0))
                shelf_density_scores.append(float(density))

                plotted_bgr = result.plot(line_width=1, font_size=0.5, labels=False, boxes=True)
                overlay_text = f"Detections: {detection_count}"
                cv2.rectangle(plotted_bgr, (8, 8), (180, 34), (0, 0, 0), thickness=-1)
                cv2.putText(
                    plotted_bgr,
                    overlay_text,
                    (14, 28),
                    cv2.FONT_HERSHEY_SIMPLEX,
                    0.55,
                    (255, 255, 255),
                    1,
                    cv2.LINE_AA,
                )
                annotated_rgb = cv2.cvtColor(plotted_bgr, cv2.COLOR_BGR2RGB)
                st.image(
                    annotated_rgb,
                    caption=(
                        f"{idx}. {file.name} | primary={detection_count}, secondary={secondary_detection_count}, "
                        f"shelf_density={density:.2%}"
                    ),
                    use_container_width=True,
                )

            if shop_video_file is not None and video_analysis.get("status") not in ("decode_failed", "error"):
                if store_class_union and (not video_class_union):
                    video_analysis["status"] = "critical_video_context_mismatch"
                    video_analysis["details"] = {
                        **(video_analysis.get("details") or {}),
                        "store_classes": sorted(list(store_class_union)),
                        "video_classes": [],
                        "reason": "Store images contain product classes, but video contains none at conf>0.4.",
                    }
                elif store_class_union and video_class_union:
                    inter = store_class_union & video_class_union
                    union = store_class_union | video_class_union
                    jacc = _safe_div(len(inter), len(union), 0.0) if union else 0.0
                    if jacc < 0.10:
                        video_analysis["status"] = "critical_video_context_mismatch"
                        video_analysis["details"] = {
                            **(video_analysis.get("details") or {}),
                            "store_classes": sorted(list(store_class_union)),
                            "video_classes": sorted(list(video_class_union)),
                            "jaccard": float(jacc),
                            "reason": "Video classes differ significantly from store image classes.",
                        }

            avg_shelf_density = float(np.mean(shelf_density_scores)) if shelf_density_scores else 0.0
            avg_class_diversity = float(np.mean(unique_class_counts)) if unique_class_counts else 0.0
            detections_per_image = _safe_div(total_detections, max(len(uploaded_files), 1), 0.0)
            secondary_detections_per_image = _safe_div(secondary_total_detections, max(len(uploaded_files), 1), 0.0)
            if total_detections > 0:
                aggregate_gap = _safe_div(abs(total_detections - secondary_total_detections), max(1, total_detections), 0.0)
                if aggregate_gap > 0.20:
                    review_required_flag = True
            else:
                aggregate_gap = 0.0

            truth_confidence = (security_summary or {}).get("confidence", 1.0)
            truth_penalty = 1.0 - truth_confidence
            inventory_val = (total_detections * 850.0) + (avg_shelf_density * 200000.0)
            inventory_val *= max(0.2, truth_confidence)
            truth_layer_result = None
            stock_staging_flag = None
            bill_total_amount = None
            if supplier_bill_file is not None:
                supplier_bill_bytes = supplier_bill_file.getvalue()
                suffix = os.path.splitext(supplier_bill_file.name)[1] or ".png"
                bill_image_path = _write_temp_file(supplier_bill_bytes, suffix)
                if bill_image_path:
                    try:
                        truth_layer_result = run_truth_layer(
                            vision_stock_value=inventory_val,
                            supplier_bill_image_path=bill_image_path,
                        )
                    finally:
                        _safe_remove(bill_image_path)
                bill_total_amount = (truth_layer_result or {}).get("bill_total_amount")
                if truth_layer_result and truth_layer_result.get("truth_flags"):
                    stock_staging_flag = "potential_stock_staging"

                if supplier_payment_receipt_file is not None:
                    pay_bytes = supplier_payment_receipt_file.getvalue()
                    psuffix = os.path.splitext(supplier_payment_receipt_file.name)[1] or ".png"
                    pay_path = _write_temp_file(pay_bytes, psuffix)
                    pay_data = {}
                    if pay_path:
                        try:
                            pay_data = process_payment_receipt(pay_path)
                        finally:
                            _safe_remove(pay_path)

                    bill_date = (truth_layer_result or {}).get("bill_document_date")
                    payment_date = (pay_data or {}).get("payment_date")
                    payment_reconciliation["bill_date"] = bill_date
                    payment_reconciliation["payment_date"] = payment_date
                    if bill_date and payment_date:
                        payment_reconciliation["status"] = "matched" if bill_date == payment_date else "mismatch"
                    else:
                        payment_reconciliation["status"] = "insufficient_data"

            if bill_total_amount is not None:
                inventory_val = _safe_div(inventory_val + float(bill_total_amount), 2.0, inventory_val)

            fraud_flag_count = 0
            if security_summary and security_summary.get("has_duplicate_flag"):
                fraud_flag_count += 1
            if security_summary and security_summary.get("has_location_spoof_flag"):
                fraud_flag_count += 1
            if stock_staging_flag:
                fraud_flag_count += 1
            if review_required_flag:
                fraud_flag_count += 1

            fraud_penalty = min(0.5, 0.1 * fraud_flag_count)

            vision_features = {
                "shelf_density": float(avg_shelf_density),
                "sku_diversity": float(max(1.0, avg_class_diversity * 12.0)),
                "inventory_val": float(inventory_val),
                "freshness_score": float(max(0.1, 1.0 - (0.4 * truth_penalty) - fraud_penalty)),
                "brand_visibility": float(min(1.0, _safe_div(detections_per_image, 40.0, 0.0))),
                "shelf_layers": float(max(1.0, round(_safe_div(detections_per_image + secondary_detections_per_image, 16.0, 1.0)))),
                "promo_presence": float(1 if (truth_confidence >= 0.8 and fraud_flag_count == 0) else 0),
            }

            geo_bundle = build_geo_feature_bundle(
                lat=effective_lat,
                lon=effective_lon,
                city_name=store_city.strip() if store_city.strip() else None,
                radius_m=500,
                use_live_osm=True,
                fast_live_mode=True,
                address_text=store_address_text.strip() if store_address_text.strip() else None,
            )
            geo_features = dict(geo_bundle or {})

            geo_features.setdefault("node_density", float(geo_features.get("node_density", 0.0)))
            geo_features.setdefault("competition_density", float(geo_features.get("competition_density", 0.0)))
            ccc_value = float(calculate_ccc(inventory_days, receivable_days, payable_days))
            geo_features["ccc"] = float(ccc_value)

            fusion_fraud_flag = None
            if (security_summary or {}).get("internet_scraped_lock"):
                fusion_fraud_flag = "CRITICAL_FRAUD: INTERNET_SCRAPED_EVIDENCE"
            elif (security_summary or {}).get("strict_duplicate_lock"):
                fusion_fraud_flag = "CRITICAL_FRAUD: DUPLICATE_EVIDENCE_LOCK"
            elif video_analysis.get("status") == "critical_video_context_mismatch":
                fusion_fraud_flag = "CRITICAL_FRAUD: VIDEO_CONTEXT_MISMATCH"

            underwriting = assemble_underwriting_output(
                model=model,
                category_mix=cat_mix,
                vision_features=vision_features,
                geo_features=geo_features,
                trust_score=(security_summary or {}).get("confidence", 1.0),
                ccc_value=ccc_value,
                fraud_flag=fusion_fraud_flag,
                inventory_days=inventory_days,
                receivable_days=receivable_days,
                payable_days=payable_days,
            )

            feature_names = underwriting["feature_names"]
            final_input = underwriting["final_input"]
            est_revenue = underwriting["estimated_revenue"]
            net_income = underwriting["net_income"]
            base_loan = underwriting["base_loan"]
            recommended_loan = underwriting["adjusted_loan"]
            ccc_value = underwriting["ccc"]
            ccc_adjustment = underwriting["ccc_adjustment"]
            fusion_fraud_flag = underwriting.get("fraud_flag")

            st.markdown("### Final Credit Verdict")
            c1, c2, c3 = st.columns(3)
            c1.metric("Est. Monthly Revenue", f"₹{int(est_revenue):,}")
            c2.metric("CCC Tier", f"{underwriting.get('ccc_tier') or 'n/a'}")
            if (security_summary or {}).get("strict_duplicate_lock") or (security_summary or {}).get("internet_scraped_lock"):
                c3.write("Maximum Credit Exposure")
                if (security_summary or {}).get("internet_scraped_lock"):
                    c3.error("Rejected (internet scraped evidence)")
                else:
                    c3.error("Blocked (duplicate evidence)")
            else:
                c3.metric("Maximum Credit Exposure (Adjusted)", f"₹{int(recommended_loan):,}")

            st.markdown("### CCC Adjustment (Loan Modifier)")
            st.write(f"CCC: `{ccc_value:.1f}` days")
            st.write(
                f"Base Loan (from income): `₹{int(base_loan):,}` → "
                f"CCC-adjusted: `₹{int(underwriting['ccc_adjusted_loan']):,}` "
                f"(tier=`{ccc_adjustment.get('ccc_tier')}`, factor=`{ccc_adjustment.get('adjustment_factor')}`)"
            )

            st.markdown("### Collateral Vision Signals")
            v1, v2, v3 = st.columns(3)
            v1.metric("Total Detections", f"{int(total_detections)}")
            v2.metric("Avg Shelf Density", f"{avg_shelf_density:.2%}")
            v3.metric("Model Variance Audit", f"{aggregate_gap:.1%}")
            if bill_total_amount is not None:
                st.write(f"OCR Bill Total Used: ₹{float(bill_total_amount):,.2f}")
            if truth_layer_result and truth_layer_result.get("supplier_name"):
                st.write(f"OCR Supplier Name: {truth_layer_result['supplier_name']}")

            st.markdown("### Explainable Credit Decision")
            explainer = shap.TreeExplainer(model)
            X_explain = pd.DataFrame(final_input, columns=feature_names)
            shap_values = explainer(X_explain)
            fig, ax = plt.subplots(figsize=(10, 5))
            shap.plots.bar(shap_values[0], show=False)
            st.pyplot(fig)

            representative_image = Image.fromarray(last_image_rgb) if last_image_rgb is not None else Image.new("RGB", (200, 200))
            alerts = check_fraud_flags(representative_image, effective_lat, effective_lon)
            if low_res_count > 0:
                alerts.append(f"LOW_RES_IMAGE_SET: {low_res_count} uploaded image(s) are low resolution.")

            system_confidence = (security_summary or {}).get("confidence", 1.0)
            if (security_summary or {}).get("strict_duplicate_lock"):
                system_confidence = 0.1
            if (security_summary or {}).get("internet_scraped_lock"):
                system_confidence = 0.0
            if fusion_fraud_flag:
                system_confidence = 0.0
            if security_summary and security_summary.get("has_duplicate_flag"):
                alerts.append("duplicate_evidence_detected")
            if security_summary and security_summary.get("has_location_spoof_flag"):
                alerts.append("location_spoofing_attempt")
            if security_summary and security_summary.get("has_metadata_stripped_flag"):
                alerts.append("metadata_stripped_suspicious")
            if (security_summary or {}).get("location_mismatch_fraud"):
                alerts.append("LOCATION_MISMATCH_FRAUD: Image metadata appears from a different city")
            if (security_summary or {}).get("suspicious_source_count", 0) > 0:
                alerts.append("SUSPICIOUS_SOURCE: Screenshot/Download filename patterns detected")
            if (security_summary or {}).get("stale_evidence_count", 0) > 0:
                alerts.append("STALE_EVIDENCE: EXIF Date Taken older than 48 hours")
            if (security_summary or {}).get("internet_scraped_lock"):
                alerts.append("INTERNET_SCRAPED_EVIDENCE: No EXIF + generic filename")
            if video_analysis.get("status") == "critical_video_context_mismatch":
                alerts.append("CRITICAL_FRAUD: VIDEO_CONTEXT_MISMATCH")
                system_confidence = min(system_confidence, 0.0)
            if staged_video_upload:
                alerts.append("STAGED_VIDEO_UPLOAD: Video resolution/aspect differs from store images")
            if stock_staging_flag:
                alerts.append(f"{stock_staging_flag}")
                system_confidence = min(system_confidence, 0.2)
            if review_required_flag:
                alerts.append("Review Required: primary-vs-secondary detection mismatch > 20%")
                system_confidence = min(system_confidence, 0.5)

            guardian_flags = []
            if security_summary and security_summary.get("has_location_spoof_flag"):
                guardian_flags.append("location_spoofing_attempt")
            if security_summary and security_summary.get("has_duplicate_flag"):
                guardian_flags.append("duplicate_evidence_detected")
            if (security_summary or {}).get("internet_scraped_lock"):
                guardian_flags.append("internet_scraped_evidence")
            if (security_summary or {}).get("location_mismatch_fraud"):
                guardian_flags.append("location_mismatch_fraud")
            if video_analysis.get("status") == "critical_video_context_mismatch":
                guardian_flags.append("video_context_mismatch")
            if staged_video_upload:
                guardian_flags.append("staged_video_upload")
            if stock_staging_flag:
                guardian_flags.append(stock_staging_flag)
            if review_required_flag:
                guardian_flags.append("review_required_dual_model_mismatch")

            st.sidebar.markdown("### Risk Assessment")
            if guardian_flags:
                st.sidebar.error("CRITICAL FLAGS: " + " | ".join(guardian_flags))
            else:
                st.sidebar.success("No guardian fraud flags triggered.")

            st.markdown("### System Trust Score")
            st.metric("System Trust Score", f"{system_confidence:.1f}")

            if alerts:
                for a in alerts:
                    st.error(a)
            else:
                st.success("Multi-Signal Consistency Verified")

            st.markdown("### Scanning Summary Output")
            source_status = "Original"
            if (security_summary or {}).get("suspicious_source_count", 0) > 0:
                source_status = "Screenshot/Download (Suspicious)"
            st.write(f"**Verification of Image Source**: {source_status}")
            st.write(
                f"**Government Census Match**: "
                f"{bool(geo_features.get('government_census_matched'))} "
                f"(level=`{geo_features.get('government_census_match_level', 'none')}`)"
            )

            if video_analysis["status"] == "not_provided":
                st.write("**Video Analysis Status**: Not provided")
            elif video_analysis["status"] == "critical_video_context_mismatch":
                st.write("**Video Analysis Status**: CRITICAL_FRAUD (Video context mismatch)")
            elif video_analysis["status"] in ("ok_consistent", "ok_inconsistent"):
                st.write(
                    "**Video Analysis Status**: "
                    + ("Consistent" if video_analysis["status"] == "ok_consistent" else "Inconsistent (Review)")
                )
            else:
                st.write(f"**Video Analysis Status**: {video_analysis['status']}")
            if staged_video_upload:
                st.write("**Video Upload Integrity**: STAGED_VIDEO_UPLOAD flagged")

            if payment_reconciliation["status"] == "not_provided":
                st.write("**Payment-to-Bill Reconciliation Result**: Not provided")
            elif payment_reconciliation["status"] == "matched":
                st.write(
                    f"**Payment-to-Bill Reconciliation Result**: Matched (`{payment_reconciliation['payment_date']}`)"
                )
            elif payment_reconciliation["status"] == "mismatch":
                st.write(
                    f"**Payment-to-Bill Reconciliation Result**: Mismatch "
                    f"(bill=`{payment_reconciliation['bill_date']}`, payment=`{payment_reconciliation['payment_date']}`)"
                )
            else:
                st.write("**Payment-to-Bill Reconciliation Result**: Insufficient data to reconcile dates")

            rejection_reasons = []
            if (security_summary or {}).get("internet_scraped_lock"):
                rejection_reasons.append("Rejected due to internet scraped evidence (no EXIF + generic filename).")
            if video_analysis.get("status") == "critical_video_context_mismatch":
                rejection_reasons.append("Rejected due to video context mismatch (video classes do not match store images).")
            if staged_video_upload:
                rejection_reasons.append("Rejected due to staged video upload (aspect/res mismatch).")
            if (security_summary or {}).get("suspicious_source_count", 0) > 0:
                rejection_reasons.append("Rejected due to screenshot/download source patterns in filenames.")
            if (security_summary or {}).get("location_mismatch_fraud"):
                rejection_reasons.append("Rejected due to location mismatch fraud (different city metadata).")
            if (security_summary or {}).get("strict_duplicate_lock"):
                rejection_reasons.append("Rejected due to duplicate evidence (pHash match in history).")
            if stock_staging_flag:
                rejection_reasons.append("Rejected due to inconsistent stock-to-bill ratio (potential stock staging).")
            if review_required_flag:
                rejection_reasons.append("Rejected due to inconsistent model detections (dual-model mismatch).")
            if payment_reconciliation.get("status") == "mismatch":
                rejection_reasons.append("Rejected due to payment date not matching bill date.")

            if not rejection_reasons and system_confidence < 0.2:
                rejection_reasons.append("Rejected due to low trust score after multi-signal checks.")

            source_status = "Original"
            if (security_summary or {}).get("suspicious_source_count", 0) > 0:
                source_status = "Screenshot/Download (Suspicious)"

            if video_analysis.get("status") == "critical_video_context_mismatch":
                video_status = "CRITICAL_FRAUD: VIDEO_CONTEXT_MISMATCH"
            else:
                video_status = str(video_analysis.get("status"))

            if payment_reconciliation.get("status") == "matched":
                pay_status = f"Matched ({payment_reconciliation.get('payment_date')})"
            elif payment_reconciliation.get("status") == "mismatch":
                pay_status = f"Mismatch (bill={payment_reconciliation.get('bill_date')}, payment={payment_reconciliation.get('payment_date')})"
            else:
                pay_status = str(payment_reconciliation.get("status"))

            report_lines = [
                "SCANNING SUMMARY OUTPUT",
                f"- Verification of Image Source: {source_status}",
                f"- Video Analysis Status: {video_status}",
                f"- Payment-to-Bill Reconciliation Result: {pay_status}",
                f"- Trust score: {system_confidence:.2f}",
                "",
                "WHY TRUST SCORE IS LOW / REJECTION TRIGGERS",
            ] + (["- " + r for r in rejection_reasons] if rejection_reasons else ["- Approved (no rejection reasons)."]) + [
                "",
                "TECHNICAL CONTEXT",
                f"- Generated at: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
                f"- Effective location: lat={effective_lat:.5f}, lon={effective_lon:.5f}",
                f"- Estimated monthly revenue (model output): {float(est_revenue):.2f}",
            ]

            pdf_data = _pdf_bytes("KiranaFlow AI — Scanning & Decision Report", report_lines)
            if pdf_data:
                st.download_button(
                    "Download PDF Report",
                    data=pdf_data,
                    file_name="kirana_scan_report.pdf",
                    mime="application/pdf",
                )