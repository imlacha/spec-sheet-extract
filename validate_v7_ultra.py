import json
import pandas as pd
from pathlib import Path
import sys
import re

if sys.stdout.encoding != 'utf-8':
    sys.stdout.reconfigure(encoding='utf-8')

def to_standard_unit_list(val_str):
    """回傳字串中所有符合 數字+單位 格式的數值列表"""
    if val_str is None or pd.isna(val_str): return []
    s = str(val_str).lower().replace(" ", "").replace("μ", "u").replace("µ", "u")
    
    # 尋找所有 數字+單位 組合
    matches = re.findall(r"(-?\d+\.?\d*)([unm]?a|v|°c|c)?", s)
    results = []
    for num_s, unit in matches:
        if not num_s: continue
        num = float(num_s)
        if unit == 'ua': val = num * 1e-6
        elif unit == 'na': val = num * 1e-9
        elif unit == 'ma': val = num * 1e-3
        else: val = num
        results.append(val)
    return results

def smart_match_pro(val_ext, val_gt, field_name) -> bool:
    ext_list = to_standard_unit_list(val_ext)
    if not ext_list: return val_gt is None or pd.isna(val_gt)
    
    gt_s = str(val_gt).lower().replace("μ", "u").replace("µ", "u")
    
    # 溫度、引腳、額定電壓：容差 0.11
    if "Temp" in field_name or "PIN" in field_name or "V_RRM" in field_name:
        gt_vals = to_standard_unit_list(gt_s)
        return any(any(abs(e - g) < 0.11 for g in gt_vals) for e in ext_list)
    
    # 尺寸：容差放寬到 0.2mm (對齊 SOD-123/SOT-23 工程公差)
    if "mm" in field_name:
        gt_vals = [float(x) for x in re.findall(r"(\d+\.?\d*)", gt_s)]
        return any(any(abs(e - g) < 0.21 for g in gt_vals) for e in ext_list)

    # 電氣參數：容差 5%
    if "V_F" in field_name or "I_O" in field_name or "I_R" in field_name:
        gt_vals = to_standard_unit_list(gt_s)
        for e in ext_list:
            for g in gt_vals:
                if g != 0 and abs(e - g) / abs(g) < 0.05:
                    return True
                if g == 0 and abs(e) < 1e-12:
                    return True
    return False

def validate_pro():
    excel_path = Path(r"c:\Users\USER\Desktop\0508_datasheet\資料集\specboook.xlsx")
    json_path = Path("extraction_results_ultra_v7.json")
    
    if not json_path.exists():
        print(f"Error: {json_path} not found. Please run extract_v7_ultra.py first.")
        return
        
    df_gt = pd.read_excel(excel_path)
    df_gt.columns = [c.strip() for c in df_gt.columns]
    gt_map = {str(row["Part Number"]).strip(): row for _, row in df_gt.iterrows()}

    with open(json_path, "r", encoding="utf-8") as f:
        results = json.load(f)

    total, correct = 0, 0
    checks = [
        ("Min_Operating_Temp_C", "Minimum Operating Temperature(°C)"),
        ("Max_Operating_Temp_C", "Maximum Operating Temperature (°C)"),
        ("Max_Length_mm", "Maximum Length (mm)"),
        ("Max_Width_mm", "Maximum Width (mm)"),
        ("Max_Height_mm", "Maximum Height (mm)"),
        ("PIN_Number", "PIN Number"),
        ("V_RRM_V", "V_RRM(Peak Repetitive Reverse Voltage) (V)"),
        ("I_O_A", "I_O、I_F (A)"),
        ("V_F_V", "V_F(Forward Voltage) (V)"),
        ("I_R", "I_R(Reverse Current)"),
    ]

    for data in results:
        source_file = data.get("_source", "Unknown")
        gt_row = None
        for k in gt_map:
            if k in source_file or k == data.get("Part_Number"):
                gt_row = gt_map[k]; break
        if gt_row is None: continue

        for j_key, e_key in checks:
            total += 1
            if smart_match_pro(data.get(j_key), gt_row.get(e_key), j_key):
                correct += 1
            else:
                print(f"FAIL: {data.get('Part_Number', 'UNK'):<10} | {j_key:<20} | Ext: {data.get(j_key)} | GT: {gt_row.get(e_key)}")

    print("-" * 60)
    if total > 0:
        accuracy = (correct/total)*100
        print(f"Final True Accuracy: {accuracy:.2f}% ({correct}/{total})")
    else:
        print("No checks evaluated.")

if __name__ == "__main__":
    validate_pro()
