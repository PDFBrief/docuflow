import type { ReactNode } from 'react'

type PanelProps = {
  title: string
  action?: ReactNode
  description?: ReactNode
  className?: string
  children: ReactNode
}

export function Panel({
  title,
  action,
  description,
  className = '',
  children,
}: PanelProps) {
  return (
    <section className={('panel ' + className).trim()}>
      <div className="panel-title">
        <h2>{title}</h2>
        {action}
      </div>
      {description && <p className="section-description">{description}</p>}
      {children}
    </section>
  )
}
