
import os
import wave
import sounddevice as sd
import pyttsx3

from dotenv import load_dotenv
from google import genai
from PIL import Image

# 1. Connect to Gemini
load_dotenv()

client = genai.Client(
    api_key=os.environ["GEMINI_API_KEY"]
)

model_name = "gemini-3.5-flash-lite"

# 2. Record the user's question
duration = 5
sample_rate = 16000

print("Speak your question now...")

audio = sd.rec(
    int(duration * sample_rate),
    samplerate=sample_rate,
    channels=1,
    dtype="int16"
)

sd.wait()

print("Recording finished!")

# 3. Save the audio recording
with wave.open("question.wav", "wb") as file:
    file.setnchannels(1)
    file.setsampwidth(2)
    file.setframerate(sample_rate)
    file.writeframes(audio.tobytes())

# 4. Convert speech to text
audio_file = client.files.upload(
    file="question.wav"
)

transcription = client.models.generate_content(
    model=model_name,
    contents=[
        "Transcribe the spoken words exactly. "
        "Return only the transcription.",
        audio_file
    ]
)

question = transcription.text

print("Your question:", question)

if not question or not question.strip():
    raise ValueError("No speech was transcribed.")

# 5. Load the image
image = Image.open("test.jpg")

# 6. Ask Gemini to analyze the image
instructions = """
You are a visual assistant for blind users.
Answer using only evidence visible in the image.
Keep answers short and clear.
If you cannot determine the answer, say "I'm not sure".
Never claim that a situation is safe.
Answer in the same language as the question.
"""

response = client.models.generate_content(
    model=model_name,
    contents=[
        instructions + "\nQuestion: " + question,
        image
    ]
)

# 7. Display the answer
print("AI Answer:", response.text)


# # 8. Convert the AI answer into speech

# answer = response.text

# if answer:
#     engine = pyttsx3.init()

#     # Set speaking speed
#     engine.setProperty("rate", 150)

#     # Set volume
#     engine.setProperty("volume", 1.0)

#     print("Speaking the answer...")

#     engine.say(answer)
#     engine.runAndWait()

#     print("Finished speaking!")
# else:
#     print("No answer was generated.")


# 8. Convert the AI answer into speech

answer = response.text

if answer:
    engine = pyttsx3.init()
    voices = engine.getProperty("voices")

    # Choose a voice based on the question language
    is_french = any(
        word in question.lower()
        for word in [
            "quel", "quelle", "quels", "quelles",
            "quoi", "comment", "décris",
            "est-ce", "bonjour", "devant"
        ]
    )

    language = "french" if is_french else "english"

    for voice in voices:
        name = voice.name.lower()
        voice_languages = str(voice.languages).lower()

        if language in name or (
            "fr" in voice_languages if is_french
            else "en" in voice_languages
        ):
            engine.setProperty("voice", voice.id)
            print("Selected voice:", voice.name)
            break
    else:
        print("No matching voice found. Using default voice.")

    engine.setProperty("rate", 150)
    engine.setProperty("volume", 1.0)

    engine.say(answer)
    engine.runAndWait()
else:
    print("No answer was generated.")
