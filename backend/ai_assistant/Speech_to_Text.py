
import os
import wave
import sounddevice as sd

from dotenv import load_dotenv
from google import genai

# 1. Load Gemini API key
load_dotenv()

client = genai.Client(
    api_key=os.environ["GEMINI_API_KEY"]
)

# 2. Set recording details
duration = 5
sample_rate = 16000

print("Recording... Speak now!")

# 3. Record your voice
audio = sd.rec(
    int(duration * sample_rate),
    samplerate=sample_rate,
    channels=1,
    dtype="int16"
)

sd.wait()

print("Recording finished!")

# 4. Save the recording
with wave.open("question.wav", "wb") as file:
    file.setnchannels(1)
    file.setsampwidth(2)
    file.setframerate(sample_rate)
    file.writeframes(audio.tobytes())

# 5. Upload the recording to Gemini
audio_file = client.files.upload(
    file="question.wav"
)

# 6. Convert speech into text
response = client.models.generate_content(
    model="gemini-3.5-flash-lite",
    contents=[
        "Transcribe the spoken words exactly. "
        "Return only the transcription.",
        audio_file
    ]
)

# 7. Display the transcription
print("You said:", response.text)
