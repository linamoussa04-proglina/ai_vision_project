import type {
  Answer,
  Frame,
  LinkedUser,
  Question,
  Session,
  ViewerToken,
} from '../types/api';

const now = () => new Date().toISOString();

const linkedUsers: LinkedUser[] = [
  {
    id: 'user_demo_01',
    display_name: 'Amina (camera user)',
    role: 'camera_user',
    has_active_session: true,
  },
  {
    id: 'user_demo_02',
    display_name: 'Karim (family)',
    role: 'family_member',
    has_active_session: false,
  },
];

const sessions: Record<string, Session> = {
  user_demo_01: {
    id: 'sess_mock_001',
    user_id: 'user_demo_01',
    status: 'active',
    started_at: new Date(Date.now() - 5 * 60 * 1000).toISOString(),
    ended_at: null,
    livekit_room_name: 'room_sess_mock_001',
  },
};

const frames = Array.from({ length: 10 }).map((_, i) => ({
  id: `frame_mock_${i.toString().padStart(3, '0')}`,
  captured_at: new Date(Date.now() - i * 5000).toISOString(),
  image_url: `https://picsum.photos/seed/f${i}/320/240`,
  width: 320,
  height: 240,
  quality_score: 0.95 - i * 0.03,
  is_key_frame: i % 3 === 0,
  ocr_snippet: i % 3 === 0 ? `Mock OCR line ${i}` : null,
})) satisfies Frame[];

const questions: Question[] = [
  {
    id: 'q_mock_001',
    session_id: 'sess_mock_001',
    question_text: 'What was written on the door I just passed?',
    language: 'en',
    status: 'completed',
    asked_at: new Date(Date.now() - 2 * 60 * 1000).toISOString(),
  },
  {
    id: 'q_mock_002',
    session_id: 'sess_mock_001',
    question_text: 'Quel est le panneau devant moi ?',
    language: 'fr',
    status: 'completed',
    asked_at: new Date(Date.now() - 60 * 1000).toISOString(),
  },
];

const answers: Record<string, Answer> = {
  q_mock_001: {
    question_id: 'q_mock_001',
    answer_text: 'The door sign said "Maintenance — Staff Only".',
    language: 'en',
    is_uncertain: false,
    audio_url: null,
    status: 'completed',
    evidence: [
      {
        frame_id: 'frame_mock_000',
        captured_at: frames[0].captured_at,
        image_url: frames[0].image_url,
        ocr_snippet: 'Maintenance — Staff Only',
        relevance_score: 0.93,
      },
    ],
  },
  q_mock_002: {
    question_id: 'q_mock_002',
    answer_text: 'Le panneau indique "Salle de réunion B2".',
    language: 'fr',
    is_uncertain: false,
    audio_url: null,
    status: 'completed',
    evidence: [
      {
        frame_id: 'frame_mock_003',
        captured_at: frames[3].captured_at,
        image_url: frames[3].image_url,
        ocr_snippet: 'Salle de réunion B2',
        relevance_score: 0.88,
      },
    ],
  },
};

export const getMock = {
  linkedUsers: (): LinkedUser[] => linkedUsers,
  activeSession: (userId: string): Session | null => sessions[userId] ?? null,
  viewerToken: (sessionId: string): ViewerToken => ({
    token: `mock_viewer_token_${sessionId}`,
    url: 'wss://mock.livekit.local',
    room_name: `room_${sessionId}`,
  }),
  frames: (sessionId: string): Frame[] => {
    // Return all frames for the demo session
    return frames;
  },
  questions: (sessionId: string): Question[] => {
    return questions.filter((q) => q.session_id === sessionId);
  },
  answer: (questionId: string): Answer | null => answers[questionId] ?? null,
};
