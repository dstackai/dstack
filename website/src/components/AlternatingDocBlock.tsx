import { ReactNode } from 'react';
import { highlightTerms } from './highlightTerms';

export function AlternatingDocBlock({
  visual,
  title,
  children,
  paragraphs,
  action,
  imageFirst = false,
}: {
  visual: ReactNode;
  title: ReactNode;
  children?: ReactNode;
  // In place of children: text split into short paragraphs.
  paragraphs?: ReactNode[];
  action?: ReactNode;
  imageFirst?: boolean;
}) {
  return (
    <div className={`doc-alternating ${imageFirst ? 'image-first' : ''}`}>
      <div className="doc-visual">{visual}</div>
      <div>
        <h2>{title}</h2>
        {(paragraphs ?? [children]).map((paragraph, index) => (
          <p key={index}>{highlightTerms(paragraph)}</p>
        ))}
        {action && <div className="doc-action">{action}</div>}
      </div>
    </div>
  );
}
