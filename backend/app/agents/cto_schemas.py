from pydantic import BaseModel, Field
from typing import List, Optional, Literal

class CTOProposalSchema(BaseModel):
    """
    STRICT OUTPUT FORMAT for CTO Agent. 
    Any deviation will be rejected by the COO.
    """
    task_id: str = Field(..., description="Unique identifier for this task")
    risk_level: Literal["low", "medium", "high"] = Field(..., description="Assessed risk based on BUILD_LOG.md")
    action_type: Literal["read", "write", "execute", "refactor"] = Field(..., description="Type of operation")
    target_files: List[str] = Field(..., description="List of file paths to be modified or read")
    summary: str = Field(..., max_length=150, description="Concise, 1-sentence summary of the change. NO RAMBLING.")
    justification: str = Field(..., max_length=200, description="Why this change is necessary, referencing BUILD_LOG.md if applicable.")
    estimated_tokens: int = Field(..., description="Estimated token cost for this operation")
    
    class Config:
        extra = "forbid" # REJECT any extra fields or rambling text
