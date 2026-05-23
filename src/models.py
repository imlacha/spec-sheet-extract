from pydantic import BaseModel, Field
from typing import List

class ElectricalPoint(BaseModel):
    value: str = Field(description="數值含單位，例如 '150mA' 或 '0.55V'")
    condition: str = Field(description="測試測量條件，例如 'IF=10mA, TJ=25C'")

class ComponentData(BaseModel):
    initial_draft: str = Field(description="""
    Draft out the raw symbols and values from the drawing table (e.g., body length max, lead span max, etc.)
    as they appear on the package drawing or tables.
    """)
    self_criticism_and_refinement: str = Field(description="""
    Strict self-criticism and refinement:
    1. Check the target package (e.g., SOD, SOT-23, TO-277, MSBL, etc.).
    2. Compute the aspect ratio (Length / Width) mathematically using the draft values.
    3. Verify this aspect ratio against the package-specific physical profiles (e.g., SOD and TO-277 should have elongated length along lead axis; SOT-23 body length is physically larger than lead span; MSBL is elongated along pin axis).
    4. If there is an axis swap, a unit mismatch, or incorrect heatsink width used, plan the correction.
    """)
    thought_process: str = Field(description="""
    1. TARGETING & IDENTIFICATION: Identify exact Part Number being extracted from PDF file name and table columns.
    2. LEAD AXIS IDENTIFICATION: Look at the mechanical drawing and pin layout. Identify the Lead Axis (along which pins/leads extend outwards from the body) and the Body Axis (perpendicular to lead extension, representing body-only limits).
    3. WORST-CASE TOLERANCE MAXIMIZATION: Always extract the absolute MAXIMUM (Max) value from the mechanical outline table (or mathematically calculate 'Nominal + Tolerance') for worst-case layout requirements.
    4. FIELD-SPECIFIC PHYSICAL ALIGNMENT: 
       - Max_Length_mm must map to the Lead-Extension Axis (total span including leads) for SOD/TO-277/MSBL, or the body length for SOT-23.
       - Max_Width_mm must map to the Body Axis (excluding lead extensions) for SOD/TO-277/MSBL, or the lead-span total width for SOT-23.
       - Max_Height_mm must represent vertical side-view package thickness above the PCB board.
    """)
    Part_Number: str = Field(description="Target Part Number being extracted.")
    Package_Type: str = Field(description="Package type (e.g. SOT-23, SOD-323, TO-277, MSBL).")
    Min_Operating_Temp_C: float
    Max_Operating_Temp_C: float
    Max_Length_mm: float = Field(
        description="The maximum outer dimension along the Lead-Extension Axis (total span including leads, e.g. symbol HE, I, C, E1, L max) for single-axis extending packages (SOD, TO-277, MSBL, PowerDI). "
                    "For multi-pin SOT-23/SOT-323 packages, this is the plastic body length excluding pins (typically symbol D, A, or L max)."
    )
    Max_Width_mm: float = Field(
        description="The maximum dimension along the Body Axis (perpendicular to lead extension, e.g. symbol E or W max) for single-axis extending packages (SOD, TO-277, MSBL, PowerDI). "
                    "For SOD packages, you must extract the body width perpendicular to the lead axis (typically symbol E), NOT the body length (symbol D). "
                    "For TO-277/PowerDI, you must extract the plastic body width (typically symbol A or D), NOT the bottom heatsink pad width (typically symbol b1 or similar). "
                    "For SOT-23/SOT-323, this is the total outer width including the extending leads (total span, typically symbol E or HE max)."
    )
    Max_Height_mm: float = Field(
        description="The maximum vertical component height/thickness perpendicular to the PCB plane, extracted from the Side View (typically symbol A, A2, or H max). "
                    "Ensure this represents vertical thickness, NOT the body length or width."
    )
    PIN_Number: int
    I_O_A: float = Field(description="Average Rectified Current or Forward Current in Amperes (A). Convert milliamperes (mA) to Amperes (A) by dividing by 1000.")
    V_RRM_V: float
    V_F_Specs: List[ElectricalPoint] = Field(description="Complete list of all Forward Voltage (VF) rows and test conditions from the electrical tables.")
    I_R_Specs: List[ElectricalPoint] = Field(description="Complete list of all Reverse Current (IR) leakage rows and test conditions from the electrical tables.")

class CriticFeedback(BaseModel):
    is_passed: bool = Field(description="若所有欄位皆 100% 正確、符合常規幾何常識，且與目標型號對齊，填入 True；若有任何不符或錯誤，填入 False")
    thought_process: str = Field(description="逐步詳實審查每個抽取欄位 (Part Number、長寬高尺寸、溫度、電氣特性) 與原始 PDF 圖文的對照分析")
    corrections: List[str] = Field(description="具體的修正指示清單。若 is_passed 為 True，此處留空")

def check_generic_dimensions(data: dict) -> List[str]:
    """
    通用物理與幾何基本校正：
    1. 驗證尺寸必須大於零。
    2. 驗證高度（厚度）是最小維度，必然小於長度與寬度。
    """
    errors = []
    length = data.get("Max_Length_mm", 0)
    width = data.get("Max_Width_mm", 0)
    height = data.get("Max_Height_mm", 0)

    if length <= 0 or width <= 0 or height <= 0:
        errors.append("Dimensions (Length, Width, Height) must be positive physical values.")
        return errors

    if height >= length:
        errors.append(
            "Max_Height_mm is physically invalid because it is greater than or equal to Length. "
            "Height represents side-view thickness, which must always be smaller than the package length and width."
        )
    if height >= width:
        errors.append(
            "Max_Height_mm is physically invalid because it is greater than or equal to Width. "
            "Height represents side-view thickness, which must always be smaller than the package length and width."
        )
    return errors


def check_sod_geometry(data: dict, relaxed: bool) -> List[str]:
    """SOD 封裝專用幾何校正"""
    errors = []
    length = data.get("Max_Length_mm", 0)
    width = data.get("Max_Width_mm", 0)
    height = data.get("Max_Height_mm", 0)
    ratio = length / width if width > 0 else 1.0

    if length < width:
        errors.append(
            "For SOD packages, there is a Length/Width Axis Swap error!\n"
            "Physically, the maximum dimension along the primary length axis must be greater than or equal to the perpendicular width axis. Please swap the values and re-extract."
        )
        return errors

    sod_limit = 1.3 if relaxed else 1.5
    if ratio < sod_limit:
        errors.append(
            "For SOD packages, the ratio of total Length (with leads) to perpendicular body Width must represent an elongated aspect ratio. "
            "Please verify that Length is the total lead span (typically symbol HE or I) and Width is the perpendicular body width (typically symbol E)."
        )
    elif ratio < 1.75:
        errors.append(
            "For SOD packages, the ratio of total Length to body Width is physically too small. "
            "You have likely extracted the body length along the lead axis (typically symbol D max) as Width, "
            "instead of the perpendicular body width (typically symbol E or E1 max).\n"
            "Please re-examine the drawing and extract the perpendicular body width (symbol E) for Max_Width_mm."
        )

    if height >= 0.85 * width:
        errors.append(
            "For SOD packages, the package Height is physically too large compared to its Width, "
            "indicating it was likely extracted from the carrier tape pocket specification table (e.g., symbol Ko) rather than the device outline drawing. "
            "Please ignore the carrier tape tables entirely and extract the correct package thickness (height) from the side view in the mechanical drawing."
        )
    return errors


def check_to277_geometry(data: dict, relaxed: bool) -> List[str]:
    """TO-277 / DFLS / PowerDI 封裝專用幾何校正"""
    errors = []
    length = data.get("Max_Length_mm", 0)
    width = data.get("Max_Width_mm", 0)
    ratio = length / width if width > 0 else 1.0

    if length < width:
        errors.append(
            "For TO-277 / PowerDI packages, there is a Length/Width Axis Swap error!\n"
            "Physically, the maximum dimension along the primary length axis must be greater than or equal to the perpendicular width axis. Please swap the values and re-extract."
        )
        return errors

    to277_limit = 1.3 if relaxed else 1.5
    if ratio < to277_limit:
        errors.append(
            "For TO-277 / PowerDI packages, the ratio of total Length to body Width is too small. "
            "You have likely extracted the bottom metal heatsink pad width (typically symbol b1) as Width, instead of the plastic body width (typically symbol A or D).\n"
            "Please re-examine the drawing and extract the plastic body width (A or D) for Max_Width_mm, ignoring the larger bottom heatsink pad."
        )
    return errors


def check_msbl_geometry(data: dict, relaxed: bool) -> List[str]:
    """MSBL 封裝專用幾何校正"""
    errors = []
    length = data.get("Max_Length_mm", 0)
    width = data.get("Max_Width_mm", 0)
    ratio = length / width if width > 0 else 1.0

    if length < width:
        errors.append(
            "For MSBL packages, there is a Length/Width Axis Swap error!\n"
            "Physically, the maximum dimension along the primary length axis must be greater than or equal to the perpendicular width axis. Please swap the values and re-extract."
        )
        return errors

    msbl_limit = 1.1 if relaxed else 1.2
    if ratio < msbl_limit:
        errors.append(
            "For MSBL packages, the ratio of total Length to body Width is too small. "
            "Please extract the total package length including pins (typically symbol E1 or L) for Length, and body width (typically symbol D or E) for Width."
        )
    return errors


def check_sot23_geometry(data: dict, relaxed: bool) -> List[str]:
    """SOT-23 / SOT-323 封裝專用幾何校正"""
    errors = []
    length = data.get("Max_Length_mm", 0)
    width = data.get("Max_Width_mm", 0)
    pkg = str(data.get("Package_Type", "")).upper()
    is_sot323 = "SOT-323" in pkg or "SOT323" in pkg
    ratio = length / width if width > 0 else 1.0

    if is_sot323:
        # SOT-323 是極度縮小的近似正方形封裝，不進行嚴苛的軸向顛倒不等式限制
        return errors

    if length <= width:
        errors.append(
            "For SOT-23 packages, the plastic body Length (typically symbol D max, e.g. 2.8mm to 3.1mm) must be physically LARGER than the total lead-span Width (typically symbol HE or E max, e.g. 2.1mm to 2.5mm). "
            "You have likely extracted the body length for both fields, or swapped the axes. "
            "Please extract the total outer lead span width (typically symbol HE or E max) for Max_Width_mm, and body length (typically symbol D max) for Max_Length_mm."
        )
        return errors

    if ratio < 1.12:
        errors.append(
            "For SOT-23 packages, the ratio of plastic body Length to total Width is physically too small (they are almost equal). "
            "This indicates you have likely extracted the body length (nominal or max) for both fields, or swapped the axes. "
            "The total outer lead-span Width (HE or E max) must be physically and significantly smaller than the body Length (D max). "
            "Please verify that Max_Length_mm is body length D (typically 2.8mm to 3.1mm) and Max_Width_mm is total outer lead span HE/E (typically 2.1mm to 2.5mm)."
        )
    elif ratio > 1.45:
        errors.append(
            "For SOT-23 packages, the ratio of plastic body Length to total Width is physically unrealistic. "
            "You have likely extracted the body-only width (perpendicular to lead extensions, typically symbol E or E1 max, around 1.2mm to 1.4mm) as Width, instead of the total outer lead-span width including the extending pins on both sides.\n"
            "Please re-examine the package outline drawing and extract the total outer lead span width (typically symbol HE or E max) for Max_Width_mm."
        )
    return errors


PACKAGE_VALIDATORS = {
    "SOD": check_sod_geometry,
    "TO-277": check_to277_geometry,
    "TO277": check_to277_geometry,
    "DFLS": check_to277_geometry,
    "POWERDI": check_to277_geometry,
    "MSB": check_msbl_geometry,
    "MSBL": check_msbl_geometry,
    "SOT-23": check_sot23_geometry,
    "SOT23": check_sot23_geometry,
}


def py_sanity_check(data: dict, relaxed: bool = False) -> List[str]:
    """
    Python 原生幾何與物理常識自適應防呆層。
    完全不含任何硬編碼的數值上下限 (Upper/Lower bounds)，
    僅透過幾何相對比例、軸向不變量與物理合理性進行驗證。
    現在重構為高度可維護的「策略模式策略分流器」。
    """
    # 1. 執行基礎物理存在性與厚度限制檢查
    errors = check_generic_dimensions(data)
    if errors:
        return errors

    # 2. 執行 Junction 溫度合理性檢查
    min_temp = data.get("Min_Operating_Temp_C", 0)
    max_temp = data.get("Max_Operating_Temp_C", 0)
    if min_temp >= max_temp:
        errors.append("Min_Operating_Temp_C must be strictly less than Max_Operating_Temp_C.")

    # 3. 依據封裝命名，動態匹配對應的 SMT 幾何策略進行校驗
    pkg = str(data.get("Package_Type", "")).upper()
    for key, validator in PACKAGE_VALIDATORS.items():
        if key in pkg:
            errors.extend(validator(data, relaxed))
            break

    return errors
