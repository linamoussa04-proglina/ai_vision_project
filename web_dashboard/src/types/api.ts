export type Role = 'camera_user' | 'family_member' | 'admin';
export type SessionStatus = 'active' | 'stopped';

export interface LinkedUser {
  id: string;
  display_name: string;
  role: Role;
  has_active_session: boolean;
}

export interface Session {
  id: string;
  user_id: string;
  status: SessionStatus;
  started_at?: string | null; // ISO UTC
  ended_at?: string | null;
  livekit_room_name?: string;
  streaming_active?: boolean | null;
  receiver_state?: 'unavailable' | 'waiting' | 'receiving' | 'disconnected' | 'error' | 'stopped' | 'expired';
  last_received_at?: string | null;
  last_frame_rejection?: 'blurry' | 'near_duplicate' | 'invalid_image' | 'redaction_failed' | null;
  saved_frame_count?: number;
  last_frame_at?: string | null;
}

export interface Frame {
  id: string;
  captured_at: string | null; // ISO UTC
  image_url: string;
  width: number | null;
  height: number | null;
  quality_score?: number;
  is_key_frame?: boolean;
  ocr_snippet?: string | null;
  highlight_id?: string;
  object_labels?: string[];
}

export interface Question {
  id: string;
  session_id: string;
  question_text: string | null;
  language: 'en' | 'fr' | 'ar' | 'auto';
  status:
    | 'queued'
    | 'pending'
    | 'processing'
    | 'transcribing'
    | 'retrieving'
    | 'generating'
    | 'completed'
    | 'failed'
    | 'insufficient_evidence';
  asked_at: string;
  error_message?: string | null;
}

export interface EvidenceFrame {
  frame_id: string;
  captured_at: string;
  image_url: string | null;
  ocr_snippet?: string | null;
  relevance_score: number;
}

export interface Answer {
  question_id: string;
  question?: Question;
  answer_text: string | null;
  language: string;
  is_uncertain: boolean;
  audio_url: string | null;
  status: string;
  evidence: EvidenceFrame[];
}

export interface ViewerToken {
  token: string;
  url: string;
  room_name: string;
}

export interface QuestionResult {
  question: Question;
  answer: Answer | null;
}
