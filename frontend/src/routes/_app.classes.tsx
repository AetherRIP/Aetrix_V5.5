import { createFileRoute, Link } from '@tanstack/react-router'
import { DataState } from '../components/app/DataState'
import { Panel } from '../components/app/PageBlocks'
import { StatePanel } from '../components/app/StatePanel'
import { Breadcrumbs } from '../components/assignment/AssignmentBits'
import { useEngineSession } from '../lib/api/session'
import { useResource } from '../lib/api/useResource'
import { workspaceCourses, type TeacherCourse } from '../lib/api/classroom'

export const Route = createFileRoute('/_app/classes')({
  component: Classes,
})

/**
 * The class list.
 *
 * This is the door into a class: the assignments of a class are managed on the
 * class page, not by hunting through a global list.  A course the platform has
 * not allocated to this workspace is not listed, and a class-scoped account sees
 * only the courses it is assigned to.
 */
function Classes() {
  const session = useEngineSession()
  const [courses] = useResource<TeacherCourse[]>(
    `assignment-classes:${session.tenantId ?? 'none'}:${session.token ?? 'anonymous'}`,
    session.token && session.tenantId
      ? (signal) => workspaceCourses(session.tenantId!, { token: session.token, signal })
      : null,
  )

  return (
    <div className="app-stack">
      <Breadcrumbs items={[{ label: 'Classes' }]} />

      <Panel title="Your classes" note="Allocated by a platform administrator">
        <p className="app-card__body">
          Open a class to see its assignments, roster and activity. An assignment belongs to one
          class; its control centre keeps its settings, mark scheme, automation, submissions,
          results and history together.
        </p>
        <div className="app-inline-actions">
          <Link className="btn btn--small btn--outline" to="/assignments">
            All assignments
          </Link>
          <Link className="btn btn--small btn--outline" to="/classroom">
            Google Classroom
          </Link>
        </div>
      </Panel>

      {session.status !== 'ready' ? (
        <StatePanel
          tone={session.status === 'loading' ? 'wip' : 'error'}
          title={
            session.status === 'loading'
              ? 'Reading your workspace access'
              : 'The engine did not return this account’s access'
          }
          capability="GET /api/v1/me"
        >
          <p>{session.reason ?? 'Class access is confirmed by the engine, not by this page.'}</p>
        </StatePanel>
      ) : (
        <DataState state={courses} capability="GET /api/v1/workspaces/{id}/classroom/courses">
          {courses.state === 'ok' && courses.data.length === 0 ? (
            <StatePanel
              tone="empty"
              title="No class is allocated to this workspace"
              capability="GET /api/v1/workspaces/{id}/classroom/courses"
            >
              <p>
                Only a platform administrator can allocate a Classroom course. Until one is
                allocated there is no class to open, and an assignment cannot be created.
              </p>
            </StatePanel>
          ) : null}

          {courses.state === 'ok' && courses.data.length > 0 ? (
            <div className="app-grid app-grid--cards">
              {courses.data.map((course) => (
                <Link
                  key={course.allocation_id}
                  className="app-card app-class-card"
                  to="/classes/$courseId"
                  params={{ courseId: course.course_id }}
                >
                  <p className="app-class-card__kicker mono">{course.course_state}</p>
                  <p className="app-class-card__name">{course.name}</p>
                  {course.section ? (
                    <p className="app-class-card__section">{course.section}</p>
                  ) : null}
                  <p className="app-class-card__meta mono">
                    {course.students} student(s) · {course.coursework} coursework
                  </p>
                </Link>
              ))}
            </div>
          ) : null}
        </DataState>
      )}
    </div>
  )
}
