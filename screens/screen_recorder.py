from datetime import datetime
from pathlib import Path
from PIL import Image
import time
    
def screenshot(d3d, region):
    # Set timestamp and save path
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")

    # Capture specified area
    if region:
        screenshot = d3d.screenshot(region=region)
    else:
        print("No region specified for capture.")
        return None, None

    # Check if the screenshot was captured successfully
    if screenshot is None:
        print("Failed to capture screenshot. Retrying...")
        return None, None

    return screenshot, timestamp


def screenshot_ex(d3d, region):
    """Non-blocking capture: returns (image_or_previous, info) with info["is_new_frame"]."""
    if not region:
        return None, {"status": "error", "error": "no region", "is_new_frame": False}
    return d3d.screenshot_ex(region=region)
