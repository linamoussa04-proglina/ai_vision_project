import { useEffect, useState } from 'react';
import { fetchAnswer } from '../api/sessions';
import type { Answer, Question } from '../types/api';

interface Props {
  questions: Question[];
  loading?: boolean;
}

export default function QuestionHistory({ questions, loading }: Props) {
  const [open, setOpen] = useState<string | null>(null);
  const [answers, setAnswers] = useState<Record<string, Answer>>({});

  useEffect(() => {
    if (!open || answers[open]) return;
    let cancelled = false;
    fetchAnswer(open)
      .then((a) => {
        if (!cancelled) setAnswers((m) => ({ ...m, [open]: a }));
      })
      .catch(() => {});
    return () => {
      cancelled = true;
    };
  }, [open, answers]);

  if (loading) return <div className="card">Loading Q&amp;A...</div>;
  if (questions.length === 0) return <section className="card"><h2>Questions &amp; answers</h2><p className="muted">No questions to display.</p></section>;

  return (
    <div className="card">
      <h2>Questions &amp; answers</h2>
      <ul className="qa-list">
        {questions.map((q) => {
          const a = answers[q.id];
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
                  {!a ? (
                    <p className="muted">Loading answer...</p>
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