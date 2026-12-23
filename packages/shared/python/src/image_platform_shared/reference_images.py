import math


def validate_reference_image_strength(strength: float, steps: int) -> float:
    """Require a usable schedule under FluxImg2ImgPipeline's timestep calculation."""
    if not math.isfinite(strength) or not 0 <= strength <= 1:
        raise ValueError("input_image_strength must be between 0 and 1")
    # Match diffusers: positive values can still round to zero effective steps.
    initial_steps = min(steps * strength, steps)
    start_step = int(max(steps - initial_steps, 0))
    if steps - start_step < 1:
        raise ValueError("input_image_strength must leave at least one FLUX denoising step")
    return strength
