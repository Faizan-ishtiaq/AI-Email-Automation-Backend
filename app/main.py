from fastapi import FastAPI
from app.schemas import EmailInput
from app.services.email_service import analyze_email
from app.gmail_auth import router as gmail_auth_router
from fastapi.middleware.cors import CORSMiddleware


app=FastAPI()


app.add_middleware(
    CORSMiddleware,
     allow_origins=[
        "http://localhost:3000",
        "https://ai-email-automation-frontend.vercel.app",
        "https://ai-email-automation-frontend-g2d93i7bi-faizan-ishtiaqs-projects.vercel.app",
    ],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.include_router(gmail_auth_router)

@app.get("/")
def check():
    return {
  "message": "AI Email Assistant API is running!"
}

@app.post("/analyze-email")
def analyze_email_route(email_input : EmailInput):
    return analyze_email(
    email_input.sender,
    email_input.subject,
    email_input.body
)


