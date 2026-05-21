from pydantic import BaseModel, Field
from typing import List

class ElectricalPoint(BaseModel):
    value: str = Field(description="數值含單位，例如 '150mA' 或 '0.55V'")
    condition: str = Field(description="測試測量條件，例如 'IF=10mA, TJ=25C'")

class ComponentData(BaseModel):
    thought_process: str = Field(description="""
    1. TARGETING & IDENTIFICATION: Identify exact Part Number being extracted.
    2. SMT DIMENSION MAP: Identify Lead Axis (axis with extending leads/pins) and Body Axis (axis perpendicular to lead extension).
       Define: Lead Axis = Total Span including leads; Body Axis = Body-Only span excluding leads.
    3. MAXIMIZE RANGE: Ensure Length, Width, and Height are always extracted as the worst-case MAXIMUM values of their tolerance ranges.
    """)
    Part_Number: str
    Package_Type: str
    Min_Operating_Temp_C: float
    Max_Operating_Temp_C: float
    Max_Length_mm: float
    Max_Width_mm: float
    Max_Height_mm: float
    PIN_Number: int
    I_O_A: float = Field(description="平均整流電流 IF(AV) 或 順向電流，單位為安培 (Amperes)。若原規格為 150mA，請填入 0.15")
    V_RRM_V: float
    V_F_Specs: List[ElectricalPoint]
    I_R_Specs: List[ElectricalPoint]

class CriticFeedback(BaseModel):
    is_passed: bool = Field(description="若所有欄位皆 100% 正確、符合常規幾何常識，且與目標型號對齊，填入 True；若有任何不符或錯誤，填入 False")
    thought_process: str = Field(description="逐步詳實審查每個抽取欄位 (Part Number、長寬高尺寸、溫度、電氣特性) 與原始 PDF 圖文的對照分析")
    corrections: List[str] = Field(description="具體的修正指示清單。若 is_passed 為 True，此處留空")
