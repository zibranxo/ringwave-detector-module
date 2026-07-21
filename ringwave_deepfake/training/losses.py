import torch
import torch.nn as nn

def get_stage2_loss_fn(pos_weight_val: float = 1.0):
    """
    Returns the Phase 2a MVP loss function.
    
    The architecture spec defaults to BCEWithLogitsLoss with positive class 
    weighting. OC-Softmax is explicitly excluded from Phase 2a and relegated 
    to Phase 2b/3, so we only implement BCE here.
    
    Args:
        pos_weight_val: Ratio of num_real / num_fake for class balancing.
    """
    pos_weight = torch.tensor([pos_weight_val])
    return nn.BCEWithLogitsLoss(pos_weight=pos_weight)
