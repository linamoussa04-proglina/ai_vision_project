
import pyttsx3

# Initialize the text-to-speech engine
engine = pyttsx3.init()

# Set speaking speed
engine.setProperty("rate", 150)

# Set volume (between 0 and 1)
engine.setProperty("volume", 1.0)

# The text you want the computer to speak
answer = "Hello! I am your AI visual assistant."

# Speak the answer
print("AI Answer:", answer)

engine.say(answer)
engine.runAndWait()
