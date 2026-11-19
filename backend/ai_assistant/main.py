
import os
from dotenv import load_dotenv
from google import genai
from PIL import Image

# 1. Load your Gemini API key
load_dotenv()

api_key = os.getenv("GEMINI_API_KEY")

if not api_key:
    raise ValueError("GEMINI_API_KEY is missing from .env")

# 2. Connect to Gemini
client = genai.Client(api_key=api_key)

# 3. Open your test image
image = Image.open("test.jpg")

# 4. Ask the AI a question
question = "What does the sign in this image say?"

instructions = """
You are an AI visual assistant for blind users.
Answer using only information visible in the image.
Keep answers short and clear.
If you cannot identify something, say "I'm not sure".
Never claim that a situation is safe.
"""

# 5. Send the image and question to Gemini
response = client.models.generate_content(
    model="gemini-3.5-flash-lite",
    contents=[
        instructions + "\nQuestion: " + question,
        image
    ]
)

# 6. Display the answer
print("Question:", question)
print("AI Answer:", response.text)
