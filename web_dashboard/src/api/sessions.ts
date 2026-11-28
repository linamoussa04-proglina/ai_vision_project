import { api, USE_MOCK, getMock } from './client';
import type { Frame, QuestionResult, Session } from '../types/api';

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
  
  const res = await api.get<{ frames: Frame[] }>(`/api/sessions/${sessionId}/frames?include_highlights=true`);
  return res.frames;
}

export async function fetchQuestions(sessionId: string): Promise<QuestionResult[]> {
  if (USE_MOCK) {
    return getMock.questions(sessionId).map((question) => ({
      question,
      answer: getMock.answer(question.id) ?? null,
    }));
  }
  const res = await api.get<{ questions: QuestionResult[] }>(`/api/sessions/${sessionId}/questions`);
  return res.questions;
}
