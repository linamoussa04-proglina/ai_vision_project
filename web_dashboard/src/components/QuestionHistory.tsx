import { useEffect, useState } from 'react';
import { fetchQuestions } from '../api/sessions';
import type { QuestionResult } from '../types/api';

interface Props {
  sessionId: string | null;
}

export default function QuestionHistory({ sessionId }: Props) {
  const [open, setOpen] = useState<string | null>(null);
  const [questions, setQuestions] = useState<QuestionResult[]>([]);
  const [loading, setLoading] = useState(Boolean(sessionId));
  const [unavailable, setUnavailable] = useState(false);

  useEffect(() => {
    if (!sessionId) return;
    let cancelled = false;
    let polling = false;
    const refresh = async () => {
      if (polling) return;
      polling = true;
      try {
        const results = await fetchQuestions(sessionId);
        if (!cancelled) {
          setQuestions(results);
          setUnavailable(false);
        }
      } catch {
        if (!cancelled) {
          setQuestions([]);
          setOpen(null);
          setUnavailable(true);
        }
      } finally {
        polling = false;
        if (!cancelled) setLoading(false);
      }
    };
    void refresh();
    const timer = window.setInterval(refresh, 3000);
    return () => {
      cancelled = true;
      window.clearInterval(timer);
    };
  }, [sessionId]);

  if (loading) return <div className="card">Loading Q&amp;A...</div>;
  if (unavailable || questions.length === 0) return (
    <section className="card">
      <h2>Questions &amp; answers</h2>
      <p className="muted">{unavailable ? 'Question history unavailable.' : 'No questions to display.'}</p>
    </section>
  );

  return (
    <div className="card">
      <h2>Questions &amp; answers</h2>
      <ul className="qa-list">
        {questions.map(({ question: q, answer: a }) => {
          const isOpen = open === q.id;
          return (
            <li key={q.id}>
              <button className="qa-head" aria-expanded={isOpen} onClick={() => setOpen(isOpen ? null : q.id)}>
                <span className="lang">[{q.language}]</span>
                <span className="qtext">{q.question_text ?? '(audio question)'}</span>
                <span className={`status ${q.status}`}>{q.status}</span>
              </button>
              {isOpen && (
                <div className="qa-body">
                  {!a?.answer_text ? (
                    <p className="muted">{q.status === 'failed' ? 'Question could not be answered.' : 'Answer pending.'}</p>
                  ) : (
                    <>
                      <p>{a.answer_text}</p>
                      {a.is_uncertain && <p className="warn">Low confidence</p>}
                      {a.evidence.length > 0 && (
                        <div className="evidence">
                          {a.evidence.map((ev) => (
                            <div key={ev.frame_id} className="ev-item">
                              {ev.image_url && <img src={ev.image_url} alt="evidence" />}
                              {ev.ocr_snippet && <small>{ev.ocr_snippet}</small>}
                            </div>
                          ))}
                        </div>
                      )}
                    </>
                  )}
                </div>
              )}
            </li>
          );
        })}
      </ul>
    </div>
  );
}
