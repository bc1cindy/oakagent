//! Where each finding of one review run went, drawn as a line per finding: a dot for each step it
//! reached, in the step's color, ending in a cross where a step cut it or in a square in the color
//! of its comment's outcome where it was posted. A run has a few findings, so each is read alone
//! instead of summed into bands.

use iced::widget::canvas::{self, Frame, Geometry, Path, Stroke, Text};
use iced::widget::text::Alignment;
use iced::{Color, Element, Length, Point, Rectangle, Renderer, Size, Theme, mouse};
use oakdash_core::runs::RunFlow;

use crate::draw;
use crate::fit;
use crate::flow::{REWRITE, UNREAD, UNSTATED};
use crate::style::{self, Role};
use crate::weeks;

/// Where a finding stopped.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum End {
    /// Posted, with the outcome read of its comment.
    Posted(String),
    /// Cut at the step of that index, for that cause.
    Cut(usize, String),
    /// Neither posted nor cut: its run does not say where it went.
    Lost,
}

/// One finding's line.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Followed {
    /// Its title, or its id when the run kept no title.
    pub title: String,
    /// The indexes of the steps it reached, in order.
    pub reached: Vec<usize>,
    /// Whether it joined late instead of coming from the samples.
    pub joined: bool,
    /// The index of the judge that dropped it for its wording, when a rewording brought it back.
    pub reworded: Option<usize>,
    /// The indexes of the judges that checked its new wording again.
    pub rechecked: Vec<usize>,
    /// Where it stopped.
    pub end: End,
}

/// One run's findings, the posted first by their outcome in [`weeks::ORDER`], then the cut from
/// the latest step back, so the lines that went furthest lead.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Trails {
    /// The steps, in the order the run's chain gives, each other step a finding reached just
    /// before the next step that finding reached, or last.
    pub steps: Vec<String>,
    /// The findings.
    pub findings: Vec<Followed>,
}

impl Trails {
    /// Returns whether the run followed no finding.
    pub fn is_empty(&self) -> bool {
        self.findings.is_empty()
    }
}

/// Returns where each finding of `run` went. A rewording is told on its finding's line instead of
/// drawn as a step, since only the findings dropped for their wording take it.
pub fn of_run(run: &RunFlow) -> Trails {
    let mut steps: Vec<String> = run
        .chain
        .iter()
        .map(|link| link.step.clone())
        .filter(|step| step != REWRITE)
        .collect();
    for trail in &run.flow {
        for (at, step) in trail.reached.iter().enumerate() {
            if step == REWRITE || steps.contains(step) {
                continue;
            }
            let before = trail.reached[at + 1..]
                .iter()
                .find_map(|next| steps.iter().position(|known| known == next));
            steps.insert(before.unwrap_or(steps.len()), step.clone());
        }
    }
    let index = |name: &str| steps.iter().position(|step| step == name);
    let mut findings: Vec<Followed> = run
        .flow
        .iter()
        .map(|trail| {
            let end = match &trail.dropped {
                _ if trail.posted => {
                    End::Posted(trail.outcome.clone().unwrap_or_else(|| UNREAD.to_owned()))
                }
                Some(gone) => match index(&gone.step) {
                    Some(at) => End::Cut(
                        at,
                        gone.cause.clone().unwrap_or_else(|| UNSTATED.to_owned()),
                    ),
                    None => End::Lost,
                },
                None => End::Lost,
            };
            Followed {
                title: trail.title.clone().unwrap_or_else(|| trail.id.clone()),
                reached: trail
                    .reached
                    .iter()
                    .filter_map(|step| index(step))
                    .collect(),
                joined: trail.from != "samples",
                reworded: trail
                    .reworded
                    .as_ref()
                    .and_then(|again| index(again.at.as_deref()?)),
                rechecked: trail
                    .reworded
                    .iter()
                    .flat_map(|again| &again.rechecked)
                    .filter_map(|step| index(step))
                    .collect(),
                end,
            }
        })
        .collect();
    findings.sort_by_key(|found| match &found.end {
        End::Posted(outcome) => (
            0,
            weeks::ORDER
                .iter()
                .position(|known| known == outcome)
                .unwrap_or(weeks::ORDER.len()),
        ),
        End::Cut(at, _) => (1, usize::MAX - at),
        End::Lost => (2, 0),
    });
    Trails { steps, findings }
}

/// The height of the step names over the lines.
const HEAD: f32 = 28.0;
/// The height of one finding's line.
pub const ROW: f32 = 20.0;
/// The width of the titles' column.
const TITLES: f32 = 300.0;
/// The width kept right of the last column for an outcome's name.
const AFTER: f32 = 130.0;
/// The monospaced characters of a title that fit in its column.
const TITLE_CHARS: usize = 40;
/// The radius of a step's dot.
const DOT: f32 = 4.0;
/// The size of the note on a rule.
const NOTE: f32 = 10.0;
/// Half the side of an outcome's square and of a cut's cross.
const MARK: f32 = 6.0;

/// Where a drawn line stops.
#[derive(Debug, Clone, PartialEq)]
pub enum Stop {
    /// A square in the outcome's color, named beside it.
    Square(Point, Color, String),
    /// A cross in the color of the step that cut it, with the cause beside it.
    Cross(Point, Color, String),
    /// Nothing: the run does not say where it went.
    Open,
}

/// One finding drawn.
#[derive(Debug, Clone, PartialEq)]
pub struct Line {
    /// Where its title starts, and the title cut to fit.
    pub title: (Point, String),
    /// Whether its title is drawn bright, as a posted finding's is.
    pub bright: bool,
    /// The rule from its first step to where it stopped.
    pub rule: (Point, Point),
    /// A dot for each step it reached and went on from, in the step's color.
    pub dots: Vec<(Point, Color)>,
    /// Where `reworded` is written, on the rule after the judge that dropped it for its wording,
    /// when a rewording brought it back.
    pub reworded: Option<Point>,
    /// A hollow dot for each judge that only its new wording met, in the judge's color.
    pub hollow: Vec<(Point, Color)>,
    /// Where `joined` is written for a finding that joined late.
    pub joined: Option<Point>,
    /// Where it stopped.
    pub stop: Stop,
}

/// A run's findings drawn.
#[derive(Debug, Clone, PartialEq)]
pub struct Layout {
    /// The columns' names over the lines, in their step's color.
    pub heads: Vec<(Point, String, Color)>,
    /// The findings.
    pub lines: Vec<Line>,
}

/// Returns the height `trails` is drawn in.
#[expect(
    clippy::cast_precision_loss,
    reason = "counts of findings and steps are far below where an f32 loses whole numbers"
)]
pub fn height(trails: &Trails) -> f32 {
    HEAD + ROW * trails.findings.len() as f32
}

/// Returns `trails` drawn in `width`: a column per step, then one for the posted.
#[expect(
    clippy::cast_precision_loss,
    reason = "counts of findings and steps are far below where an f32 loses whole numbers"
)]
pub fn layout(trails: &Trails, width: f32) -> Layout {
    let posted = trails.steps.len();
    let gap = (width - TITLES - AFTER).max(0.0) / (posted + 1) as f32;
    let x = |at: usize| TITLES + gap * at as f32 + gap / 2.0;
    let mut heads: Vec<_> = trails
        .steps
        .iter()
        .enumerate()
        .map(|(at, name)| {
            (
                Point::new(x(at), HEAD / 2.0),
                name.clone(),
                style::step(name),
            )
        })
        .collect();
    heads.push((
        Point::new(x(posted), HEAD / 2.0),
        "posted".to_owned(),
        style::role(Role::Dim),
    ));
    let lines = trails
        .findings
        .iter()
        .enumerate()
        .map(|(row, found)| {
            let y = HEAD + ROW * row as f32 + ROW / 2.0;
            let at = |column: usize| Point::new(x(column), y);
            let (last, stop) = match &found.end {
                End::Posted(outcome) => (
                    Some(posted),
                    Stop::Square(
                        at(posted),
                        style::outcome(outcome),
                        style::outcome_name(outcome).to_owned(),
                    ),
                ),
                End::Cut(step, cause) => (
                    Some(*step),
                    Stop::Cross(at(*step), style::step(&trails.steps[*step]), cause.clone()),
                ),
                End::Lost => (found.reached.iter().copied().max(), Stop::Open),
            };
            let dots = found
                .reached
                .iter()
                .filter(|&&step| !matches!(found.end, End::Cut(cut, _) if cut == step))
                .map(|&step| (at(step), style::step(&trails.steps[step])))
                .collect();
            let hollow = found
                .rechecked
                .iter()
                .filter(|step| !found.reached.contains(step))
                .map(|&step| (at(step), style::step(&trails.steps[step])))
                .collect();
            let first = found
                .reached
                .iter()
                .chain(&found.rechecked)
                .copied()
                .min()
                .or(last)
                .unwrap_or(0);
            Line {
                title: (Point::new(0.0, y), fit::clipped(&found.title, TITLE_CHARS)),
                bright: matches!(found.end, End::Posted(_)),
                rule: (at(first), at(last.unwrap_or(first))),
                dots,
                reworded: found
                    .reworded
                    .map(|judge| Point::new(x(judge) + gap / 2.0, y)),
                hollow,
                joined: found.joined.then(|| at(first)),
                stop,
            }
        })
        .collect();
    Layout { heads, lines }
}

/// Returns `trails` drawn.
pub fn view<'a, M: 'a>(trails: &'a Trails) -> Element<'a, M> {
    iced::widget::canvas(Drawn { trails })
        .width(Length::Fill)
        .height(height(trails))
        .into()
}

/// Draws a run's findings.
struct Drawn<'a> {
    trails: &'a Trails,
}

impl<M> canvas::Program<M> for Drawn<'_> {
    type State = ();

    fn draw(
        &self,
        _state: &(),
        renderer: &Renderer,
        _theme: &Theme,
        bounds: Rectangle,
        _cursor: mouse::Cursor,
    ) -> Vec<Geometry> {
        let mut frame = Frame::new(renderer, bounds.size());
        let drawn = layout(self.trails, bounds.width);
        for (at, name, color) in &drawn.heads {
            say(&mut frame, *at, name, *color, Alignment::Center);
        }
        for line in &drawn.lines {
            let (at, title) = &line.title;
            let ink = style::role(if line.bright { Role::Text } else { Role::Faint });
            say(&mut frame, *at, title, ink, Alignment::Left);
            let rule = Path::line(line.rule.0, line.rule.1);
            frame.stroke(
                &rule,
                Stroke::default()
                    .with_width(1.0)
                    .with_color(style::role(Role::Ghost)),
            );
            for (at, color) in &line.dots {
                frame.fill(&Path::circle(*at, DOT), *color);
            }
            for (at, color) in &line.hollow {
                let ring = Stroke::default().with_width(1.5).with_color(*color);
                frame.stroke(&Path::circle(*at, DOT), ring);
            }
            if let Some(at) = line.reworded {
                noting(&mut frame, at);
            }
            if let Some(at) = line.joined {
                let before = Point::new(at.x - MARK * 2.0, at.y);
                let ghost = style::role(Role::Ghost);
                say(&mut frame, before, "joined →", ghost, Alignment::Right);
            }
            stopping(&mut frame, &line.stop);
        }
        vec![frame.into_geometry()]
    }
}

/// Writes `said` at `at` in the drawings' type.
fn say(frame: &mut Frame, at: Point, said: &str, color: Color, align: Alignment) {
    frame.fill_text(Text {
        size: 12.0.into(),
        ..draw::label(said, at, align, color)
    });
}

/// Writes `reworded` small over the rule at `at`, on a patch of the window's color that breaks
/// the rule under it.
fn noting(frame: &mut Frame, at: Point) {
    // "reworded" is 8 characters of a monospaced face about 0.6 of its size wide.
    let wide = NOTE * 0.6 * 8.0 + 4.0;
    let corner = Point::new(at.x - wide / 2.0, at.y - NOTE / 2.0);
    frame.fill_rectangle(corner, Size::new(wide, NOTE), style::window());
    frame.fill_text(Text {
        size: NOTE.into(),
        ..draw::label("reworded", at, Alignment::Center, style::note())
    });
}

/// Draws where a line stopped, with its outcome or cause beside it.
fn stopping(frame: &mut Frame, stop: &Stop) {
    let beside = |at: &Point| Point::new(at.x + MARK * 2.0, at.y);
    let dim = style::role(Role::Dim);
    match stop {
        Stop::Square(at, color, outcome) => {
            let corner = Point::new(at.x - MARK, at.y - MARK);
            frame.fill_rectangle(corner, Size::new(MARK * 2.0, MARK * 2.0), *color);
            say(frame, beside(at), outcome, dim, Alignment::Left);
        }
        Stop::Cross(at, color, cause) => {
            let cross = Path::new(|path| {
                path.move_to(Point::new(at.x - MARK, at.y - MARK));
                path.line_to(Point::new(at.x + MARK, at.y + MARK));
                path.move_to(Point::new(at.x - MARK, at.y + MARK));
                path.line_to(Point::new(at.x + MARK, at.y - MARK));
            });
            frame.stroke(&cross, Stroke::default().with_width(2.0).with_color(*color));
            let said = format!("cut: {cause}");
            say(frame, beside(at), &said, dim, Alignment::Left);
        }
        Stop::Open => {}
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use oakdash_core::runs::{Dropped, Link, Reworded, Trail};

    fn trail(id: &str, reached: &[&str], end: Option<(&str, Option<&str>)>) -> Trail {
        Trail {
            id: id.to_owned(),
            title: Some(format!("Title {id}")),
            from: "samples".to_owned(),
            samples: vec![1],
            reached: reached.iter().map(|&step| step.to_owned()).collect(),
            posted: end.is_none(),
            dropped: end.map(|(step, cause)| Dropped {
                step: step.to_owned(),
                cause: cause.map(str::to_owned),
                reason: None,
            }),
            reworded: None,
            outcome: None,
        }
    }

    fn run(flow: Vec<Trail>) -> RunFlow {
        chained(&["samples", "curator", "verify", "final"], flow)
    }

    fn chained(chain: &[&str], flow: Vec<Trail>) -> RunFlow {
        RunFlow {
            schema_version: 1,
            run: "runs/acme-widget-pr5/r1".to_owned(),
            chain: chain
                .iter()
                .map(|&step| Link {
                    step: step.to_owned(),
                })
                .collect(),
            flow,
        }
    }

    #[test]
    fn each_finding_ends_posted_with_its_outcome_or_cut_where_and_why() {
        let mut resolved = trail("f1", &["samples", "curator", "verify", "final"], None);
        resolved.outcome = Some("resolved".to_owned());
        let cut = trail(
            "f2",
            &["samples", "curator", "verify"],
            Some(("verify", Some("refuted"))),
        );
        let unstated = trail("f3", &["samples", "curator"], Some(("curator", None)));
        let unread = trail("f4", &["samples", "curator", "verify", "final"], None);

        let trails = of_run(&run(vec![cut, unstated, unread, resolved]));

        assert_eq!(trails.steps, ["samples", "curator", "verify", "final"]);
        let ends: Vec<_> = trails
            .findings
            .iter()
            .map(|found| found.end.clone())
            .collect();
        assert_eq!(
            ends,
            [
                End::Posted("resolved".to_owned()),
                End::Posted(UNREAD.to_owned()),
                End::Cut(2, "refuted".to_owned()),
                End::Cut(1, UNSTATED.to_owned()),
            ]
        );
        assert_eq!(trails.findings[0].title, "Title f1");
        assert_eq!(trails.findings[2].reached, [0, 1, 2]);
    }

    #[test]
    fn a_finding_that_joined_late_reaches_only_its_steps_and_says_so() {
        let mut joined = trail("g1", &["final"], None);
        joined.from = "guard".to_owned();
        joined.title = None;

        let trails = of_run(&run(vec![joined]));

        assert_eq!(trails.findings[0].reached, [3]);
        assert!(trails.findings[0].joined);
        assert_eq!(trails.findings[0].title, "g1");
    }

    #[test]
    fn a_finding_neither_posted_nor_cut_is_lost_and_goes_last() {
        let mut lost = trail("f1", &["samples", "curator"], None);
        lost.posted = false;
        let cut = trail("f2", &["samples"], Some(("samples", Some("duplicate"))));

        let trails = of_run(&run(vec![lost, cut]));

        assert_eq!(trails.findings[1].end, End::Lost);
    }

    #[test]
    fn a_step_only_a_finding_reached_goes_before_the_next_step_it_reached() {
        let rewritten = trail("f1", &["samples", "triage", "final"], None);
        let extra = trail("f2", &["samples", "late"], Some(("late", None)));

        let trails = of_run(&run(vec![rewritten, extra]));

        assert_eq!(
            trails.steps,
            ["samples", "curator", "verify", "triage", "final", "late"]
        );
        assert_eq!(trails.findings[0].reached, [0, 3, 4]);
    }

    #[test]
    fn a_line_has_a_dot_per_step_in_its_color_and_stops_in_its_outcome_or_cut() {
        let mut resolved = trail("f1", &["samples", "curator", "verify", "final"], None);
        resolved.outcome = Some("resolved".to_owned());
        let cut = trail(
            "f2",
            &["samples", "curator", "verify"],
            Some(("verify", Some("refuted"))),
        );
        let trails = of_run(&run(vec![resolved, cut]));

        let drawn = layout(&trails, 800.0);

        // Five columns share the 370 between the titles and the room for an outcome's name.
        let column = |at: f32| 300.0 + 74.0 * at + 37.0;
        let names: Vec<_> = drawn
            .heads
            .iter()
            .map(|(_, name, _)| name.as_str())
            .collect();
        assert_eq!(names, ["samples", "curator", "verify", "final", "posted"]);
        assert_eq!(drawn.heads[1].2, style::step("curator"));
        let posted = &drawn.lines[0];
        assert!(posted.bright);
        assert_eq!(posted.dots.len(), 4);
        assert_eq!(
            posted.dots[1],
            (Point::new(column(1.0), 38.0), style::step("curator"))
        );
        assert_eq!(
            posted.stop,
            Stop::Square(
                Point::new(column(4.0), 38.0),
                style::outcome("resolved"),
                "resolved".to_owned()
            )
        );
        let dropped = &drawn.lines[1];
        assert!(!dropped.bright);
        assert_eq!(dropped.dots.len(), 2);
        assert_eq!(
            dropped.rule,
            (Point::new(column(0.0), 58.0), Point::new(column(2.0), 58.0))
        );
        assert_eq!(
            dropped.stop,
            Stop::Cross(
                Point::new(column(2.0), 58.0),
                style::step("verify"),
                "refuted".to_owned()
            )
        );
        assert_eq!(height(&trails), 68.0);
    }

    #[test]
    fn a_long_title_is_cut_to_its_column() {
        let mut long = trail("f1", &["samples"], Some(("samples", None)));
        long.title = Some("x".repeat(60));

        let drawn = layout(&of_run(&run(vec![long])), 800.0);

        assert_eq!(drawn.lines[0].title.1.chars().count(), TITLE_CHARS);
        assert!(drawn.lines[0].title.1.ends_with('…'));
    }

    /// A finding the verify dropped for its wording, which the rewording brought back after the
    /// verify and the crosscheck checked the new wording, so it skipped the crosscheck's first
    /// pass but not the crosscheck.
    fn reworded() -> RunFlow {
        let chain = [
            "samples",
            "curator",
            "verify",
            "crosscheck",
            REWRITE,
            "final",
        ];
        let mut found = trail(
            "f1",
            &["samples", "curator", "verify", REWRITE, "final"],
            None,
        );
        found.reworded = Some(Reworded {
            at: Some("verify".to_owned()),
            rechecked: vec!["verify".to_owned(), "crosscheck".to_owned()],
        });
        chained(&chain, vec![found])
    }

    #[test]
    fn a_rewording_is_told_on_the_line_of_its_finding_not_drawn_as_a_step() {
        let trails = of_run(&reworded());

        assert_eq!(
            trails.steps,
            ["samples", "curator", "verify", "crosscheck", "final"]
        );
        let found = &trails.findings[0];
        assert_eq!(found.reached, [0, 1, 2, 4]);
        assert_eq!(found.reworded, Some(2));
        assert_eq!(found.rechecked, [2, 3]);
    }

    #[test]
    fn a_reworded_line_notes_it_after_its_judge_and_hollows_a_judge_only_its_new_wording_met() {
        let drawn = layout(&of_run(&reworded()), 800.0);

        // Six columns share the 370 between the titles and the room for an outcome's name.
        let column = |at: f32| 300.0 + 370.0 / 6.0 * at + 370.0 / 12.0;
        let line = &drawn.lines[0];
        assert_eq!(line.reworded, Some(Point::new(column(2.5), 38.0)));
        assert_eq!(
            line.hollow,
            [(Point::new(column(3.0), 38.0), style::step("crosscheck"))]
        );
        assert_eq!(line.dots.len(), 4);
    }
}
