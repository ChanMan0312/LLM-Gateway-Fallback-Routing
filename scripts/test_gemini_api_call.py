
import os
import requests
import json

# API_KEY = "gw-6tM-TUz85QmWRi-72tQh3OW941V7Xv-9KfKO2tvsIWg"
# API_KEY = "gw-8eL7Ezupub35mPFelMwEHf3akG5MVlv-V2x3a1AZzYY"
API_KEY = "AQ.Ab8RN6L0faaGXNxgNpwCpwBIehmJrcBc3lNWo5x_wP7Nm7z10w"
MODEL = "gemini-3.8-flash"

URL = (
    f"https://generativelanguage.googleapis.com/v1beta/"
    f"models/{MODEL}:generateContent"
)

headers = {
    "Content-Type": "application/json",
    "x-goog-api-key": API_KEY
}

payload = {
    "contents": [
        {
            "role": "user",
            "parts": [
                {
                    "text": "Explain how TCP three-way handshake works."
                }
            ]
        }
    ],
    "generationConfig": {
        "temperature": 0.7,
        "maxOutputTokens": 2048
    }
}

response = requests.post(
    URL,
    headers=headers,
    json=payload,
    timeout=120
)

response.raise_for_status()

result = response.json()

text = result["candidates"][0]["content"]["parts"][0]["text"]

print(text)
