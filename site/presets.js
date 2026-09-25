/**
 * derattler - Vidstab & Deshake configuration presets.
 */
window.PRESETS = {
  "handheld": {
    "label": "Handheld (Balanced)",
    "description": "Default profile for walking or general handheld footage with natural camera movement.",
    "category": "production",
    "params": {
      "shakiness": 8,
      "accuracy": 10,
      "stepsize": 6,
      "optzoom": 1,
      "zoomspeed": 0.25,
      "smoothing": 30,
      "maxshift": -1,
      "maxangle": -1.0,
      "crop": 0,
      "tripod": 0,
      "interpol": "bicubic"
    },
    "engine": "vidstab"
  },
  "mild": {
    "label": "Mild Shake",
    "description": "Light compensation for slow pans and minimal camera jitter with low zoom crop.",
    "category": "production",
    "params": {
      "shakiness": 4,
      "accuracy": 8,
      "stepsize": 6,
      "optzoom": 1,
      "zoomspeed": 0.25,
      "smoothing": 15,
      "maxshift": -1,
      "maxangle": -1.0,
      "crop": 0,
      "tripod": 0,
      "interpol": "bicubic"
    },
    "engine": "vidstab"
  },
  "action": {
    "label": "Heavy Action",
    "description": "Aggressive stabilization with adaptive zoom for running, cycling, and sports.",
    "category": "production",
    "params": {
      "shakiness": 10,
      "accuracy": 12,
      "stepsize": 6,
      "optzoom": 2,
      "zoomspeed": 0.25,
      "smoothing": 45,
      "maxshift": -1,
      "maxangle": -1.0,
      "crop": 0,
      "tripod": 0,
      "interpol": "bicubic"
    },
    "engine": "vidstab"
  },
  "tripod": {
    "label": "Virtual Tripod",
    "description": "Locks reference frame to simulate stationary mount (best for fixed shots).",
    "category": "production",
    "params": {
      "shakiness": 8,
      "accuracy": 15,
      "stepsize": 6,
      "optzoom": 1,
      "zoomspeed": 0.25,
      "smoothing": 0,
      "maxshift": -1,
      "maxangle": -1.0,
      "crop": 0,
      "tripod": 1,
      "interpol": "bicubic"
    },
    "engine": "vidstab"
  },
  "cinematic": {
    "label": "Cinematic Float",
    "description": "Extended smoothing window and motion drift limits for filmic sweeping shots.",
    "category": "production",
    "params": {
      "shakiness": 6,
      "accuracy": 12,
      "stepsize": 6,
      "optzoom": 1,
      "zoomspeed": 0.25,
      "smoothing": 60,
      "maxshift": 150,
      "maxangle": 0.5,
      "crop": 0,
      "tripod": 0,
      "interpol": "bicubic"
    },
    "engine": "vidstab"
  },
  "test_subtle_smooth": {
    "label": "[Testing] Subtle Smoothing",
    "description": "Low smoothing and low shakiness to reduce micro-jitters without losing handheld feel.",
    "category": "testing",
    "params": {
      "shakiness": 4,
      "accuracy": 10,
      "stepsize": 6,
      "optzoom": 1,
      "zoomspeed": 0.25,
      "smoothing": 20,
      "maxshift": 80,
      "maxangle": 0.3,
      "crop": 0,
      "tripod": 0,
      "interpol": "bicubic"
    },
    "engine": "vidstab"
  },
  "test_ultra_smooth": {
    "label": "[Testing] Ultra Smooth Float",
    "description": "High smoothing window (80 frames) with bounded shift/angle to test maximum steadiness.",
    "category": "testing",
    "params": {
      "shakiness": 8,
      "accuracy": 12,
      "stepsize": 6,
      "optzoom": 1,
      "zoomspeed": 0.25,
      "smoothing": 80,
      "maxshift": 200,
      "maxangle": 0.7,
      "crop": 0,
      "tripod": 0,
      "interpol": "bicubic"
    },
    "engine": "vidstab"
  },
  "test_adaptive_fast": {
    "label": "[Testing] Adaptive Zoom - Fast Recovery",
    "description": "Adaptive zoom with 0.50 zoom speed to quickly reclaim field of view after violent shake.",
    "category": "testing",
    "params": {
      "shakiness": 8,
      "accuracy": 10,
      "stepsize": 6,
      "optzoom": 2,
      "zoomspeed": 0.5,
      "smoothing": 35,
      "maxshift": -1,
      "maxangle": -1.0,
      "crop": 0,
      "tripod": 0,
      "interpol": "bicubic"
    },
    "engine": "vidstab"
  },
  "test_adaptive_gentle": {
    "label": "[Testing] Adaptive Zoom - Gentle Drift",
    "description": "Adaptive zoom with slow 0.08 zoom speed to prevent distracting optical breathing.",
    "category": "testing",
    "params": {
      "shakiness": 8,
      "accuracy": 10,
      "stepsize": 6,
      "optzoom": 2,
      "zoomspeed": 0.08,
      "smoothing": 35,
      "maxshift": -1,
      "maxangle": -1.0,
      "crop": 0,
      "tripod": 0,
      "interpol": "bicubic"
    },
    "engine": "vidstab"
  },
  "test_high_accuracy": {
    "label": "[Testing] High Accuracy Grid",
    "description": "Dense motion estimation search grid (stepsize 4, accuracy 15) for intricate textures.",
    "category": "testing",
    "params": {
      "shakiness": 7,
      "accuracy": 15,
      "stepsize": 4,
      "optzoom": 1,
      "zoomspeed": 0.25,
      "smoothing": 30,
      "maxshift": -1,
      "maxangle": -1.0,
      "crop": 0,
      "tripod": 0,
      "interpol": "bicubic"
    },
    "engine": "vidstab"
  },
  "test_tripod_tight": {
    "label": "[Testing] Strict Tripod Lock",
    "description": "Virtual tripod with maximum detector accuracy (15) and shakiness (10) for dead-still locking.",
    "category": "testing",
    "params": {
      "shakiness": 10,
      "accuracy": 15,
      "stepsize": 6,
      "optzoom": 1,
      "zoomspeed": 0.25,
      "smoothing": 0,
      "maxshift": -1,
      "maxangle": -1.0,
      "crop": 1,
      "tripod": 1,
      "interpol": "bicubic"
    },
    "engine": "vidstab"
  },
  "test_no_zoom_wide": {
    "label": "[Testing] Full Frame Wide (No Zoom)",
    "description": "Zero zoom crop (optzoom=0) to maintain 100% original field of view, showing stabilized border motion.",
    "category": "testing",
    "params": {
      "shakiness": 6,
      "accuracy": 10,
      "stepsize": 6,
      "optzoom": 0,
      "zoomspeed": 0.25,
      "smoothing": 25,
      "maxshift": -1,
      "maxangle": -1.0,
      "crop": 0,
      "tripod": 0,
      "interpol": "bicubic"
    },
    "engine": "vidstab"
  },
  "fast_deshake": {
    "label": "Fast Deshake (1-Pass)",
    "engine": "deshake",
    "description": "Fast 1-pass stabilization using ffmpeg native deshake filter. Ideal for quick turnaround.",
    "category": "production",
    "params": {
      "rx": 64,
      "ry": 64,
      "edge": "mirror",
      "blocksize": 32,
      "contrast": 125,
      "search": 0
    }
  }
};
