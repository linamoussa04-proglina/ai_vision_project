import { api, USE_MOCK, getMock } from './client';
import type { Answer, Frame, Question, Session } from '../types/api';

export async function fetchSessionStatus(sessionId: string): Promise<Session> {
  if (USE_MOCK) {
    const s = getMock.activeSession('user_demo_01');
    return s!;
  }
  // Note: You might need to add this route to the backend if the dashboard needs real-time status polling
  return api.get<Session>(`/api/sessions/${sessionId}/status`); 
}

export async function fetchFrames(sessionId: string): Promise<Frame[]> {
  if (USE_MOCK) return getMock.frames(sessionId);
  
  // Call the real backend endpoint we created in main.py
  const res = await api.get<{ frames: Frame[] }>(`/api/sessions/${sessionId}/frames`);
  
  // The backend returns the exact shape the UI expects
  return res.frames;
}

export async function fetchQuestions(sessionId: string): Promise<Question[]> {
  if (USE_MOCK) return getMock.questions(sessionId);
  // You will need to implement GET /api/sessions/{id}/questions in FastAPI later
  const res = await api.get<{ questions: Question[] }>(`/api/sessions/${sessionId}/questions`);
  return res.questions;
}

export async function fetchAnswer(questionId: string): Promise<Answer> {
  if (USE_MOCK) {
    const a = getMock.answer(questionId);
    if (!a) throw new Error('No mock answer');
    return a;
  }
  // You will need to implement GET /api/questions/{id} in FastAPI later
  return api.get<Answer>(`/api/questions/${questionId}`);
}