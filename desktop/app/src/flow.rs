//! Where the findings of review runs went, drawn as bands: one band through the steps, as wide as
//! the findings that reached each, a band out of each step for each cause it dropped findings
//! for, and the findings posted split by the outcome read of their comments. A click on a drop or
//! an outcome lists its findings. It shows the runs of many pull requests summed.

use iced::widget::canvas::{self, Frame, Geometry, Path, Stroke, Text};
use iced::widget::text::Alignment;
use iced::widget::{Column, column, text};
use iced::{Color, Element, Length, Point, Rectangle, Renderer, Size, Theme, mouse};
use oakdash_core::runs::Flows;

use crate::draw::{GAP, faded, label, write};
use crate::style::{self, Role, Tone};

/// The outcome of a posted finding whose comment has no reading yet.
pub const UNREAD: &str = "unread";
/// The cause of a drop its step gave none for.
pub const UNSTATED: &str = "unstated";
/// The drop of the findings a step neither passed on nor dropped for any cause: its records do
/// not say where they went.
pub const UNTRACED: &str = "untraced";
/// The step that rewords findings a judge dropped for their wording, which then go on.
pub const REWRITE: &str = "rewrite";

/// One finding named in a [`Bucket`].
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Finding {
    /// The finding's id.
    pub id: String,
    /// Its title, when the run kept one.
    pub title: Option<String>,
    /// Its run's folder, when the flow sums several runs.
    pub run: Option<String>,
}

/// The findings dropped for one cause, or posted with one outcome.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Bucket {
    /// The cause or the outcome.
    pub name: String,
    /// How many.
    pub count: usize,
    /// Those named: every one for a single run, a few for a sum.
    pub findings: Vec<Finding>,
}

/// One step findings went through.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Step {
    /// The step's name, such as `curator`.
    pub name: String,
    /// How many findings reached it.
    pub reached: usize,
    /// The findings it dropped, by cause, the most first.
    pub dropped: Vec<Bucket>,
}

/// Where findings went.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct Flow {
    /// The steps any finding reached, in the order findings go through them.
    pub steps: Vec<Step>,
    /// How many findings came from elsewhere than the samples, into the last step.
    pub joined: usize,
    /// How many findings a step dropped and the harness posted on its own afterwards.
    pub later: usize,
    /// How many findings a rewording brought back.
    pub reworded: usize,
    /// The findings posted, by outcome, the most first.
    pub posted: Vec<Bucket>,
}

/// A drop or an outcome picked by a click.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Pick {
    /// The `bucket`th cause of the `step`th step.
    Dropped {
        /// The step's place in [`Flow::steps`].
        step: usize,
        /// The cause's place in its [`Step::dropped`].
        bucket: usize,
    },
    /// The outcome at this place in [`Flow::posted`].
    Posted(usize),
    /// The fate at this place in the band of merged comments, which no flow draws.
    Merged(usize),
}

impl Flow {
    /// Returns how many findings were posted.
    pub fn posted_count(&self) -> usize {
        self.posted.iter().map(|bucket| bucket.count).sum()
    }

    /// Returns whether no finding went anywhere.
    pub fn is_empty(&self) -> bool {
        self.steps.is_empty() && self.posted.is_empty()
    }

    /// Returns the step's name, or `posted`, and the bucket `pick` names.
    pub fn picked(&self, pick: Pick) -> Option<(&str, &Bucket)> {
        match pick {
            Pick::Dropped { step, bucket } => {
                let found = self.steps.get(step)?;
                Some((found.name.as_str(), found.dropped.get(bucket)?))
            }
            Pick::Posted(bucket) => Some(("posted", self.posted.get(bucket)?)),
            Pick::Merged(_) => None,
        }
    }
}

/// Returns `flow` with its rewording told as `reworded` instead of a step, and with an `UNTRACED`
/// drop on each step that passed fewer findings on than it neither dropped. The findings that
/// joined enter the last step, so they do not count as passed on to it.
fn settled(mut flow: Flow) -> Flow {
    if let Some(at) = flow.steps.iter().position(|step| step.name == REWRITE) {
        flow.reworded = flow.steps.remove(at).reached;
    }
    let posted = flow.posted_count().saturating_sub(flow.later);
    let last = flow.steps.len().saturating_sub(1);
    let passed: Vec<usize> = (0..flow.steps.len())
        .map(|at| match flow.steps.get(at + 1) {
            None => posted,
            Some(next) if at + 1 == last => next.reached.saturating_sub(flow.joined),
            Some(next) => next.reached,
        })
        .collect();
    for (step, passed) in flow.steps.iter_mut().zip(passed) {
        let dropped: usize = step.dropped.iter().map(|bucket| bucket.count).sum();
        let untraced = step.reached.saturating_sub(dropped + passed);
        if untraced > 0 {
            step.dropped.push(Bucket {
                name: UNTRACED.to_owned(),
                count: untraced,
                findings: Vec::new(),
            });
        }
    }
    flow
}

/// Returns `flows` as a flow.
pub fn of_flows(flows: &Flows) -> Flow {
    let named = |examples: &[oakdash_core::runs::Example]| {
        examples
            .iter()
            .map(|example| Finding {
                id: example.id.clone(),
                title: example.title.clone(),
                run: Some(example.run.clone()),
            })
            .collect()
    };
    let count = |n: u32| usize::try_from(n).unwrap_or(usize::MAX);
    settled(Flow {
        steps: flows
            .steps
            .iter()
            .map(|step| Step {
                name: step.step.clone(),
                reached: count(step.reached),
                dropped: step
                    .dropped
                    .iter()
                    .map(|cause| Bucket {
                        name: cause.cause.clone(),
                        count: count(cause.count),
                        findings: named(&cause.examples),
                    })
                    .collect(),
            })
            .filter(|step| step.reached > 0)
            .collect(),
        joined: count(flows.joined),
        later: count(flows.later),
        reworded: 0,
        posted: flows
            .posted
            .outcomes
            .iter()
            .map(|outcome| Bucket {
                name: outcome.outcome.clone(),
                count: count(outcome.count),
                findings: named(&outcome.examples),
            })
            .collect(),
    })
}

/// The drawing's height on the page.
pub const HEIGHT: f32 = 270.0;
/// Where the nodes' tops are, under each step's name and count.
const TOP: f32 = 40.0;
/// The height of the widest band.
const MAIN: f32 = 110.0;
/// The room left of the first step, for its name.
const LEFT: f32 = 40.0;
/// The room right of the posted findings, for their outcomes.
const RIGHT: f32 = 170.0;
/// A node's width.
const NODE: f32 = 10.0;
/// How far below the widest band the drops end.
const SINK: f32 = 28.0;
/// A label's line.
const LINE: f32 = 15.0;
/// The side of the colored square beside a label that names the color's meaning.
pub const KEY: f32 = 8.0;
/// How many causes a step draws before `−N more`.
const CAUSES: usize = 4;

/// One step's place, or the posted findings'.
#[derive(Debug, Clone, PartialEq)]
pub struct Node {
    /// The step's name, or `posted`.
    pub name: String,
    /// How many findings reached it.
    pub count: usize,
    /// Its bar.
    pub bar: Rectangle,
}

/// The findings one step dropped for one cause, drawn as a band down to its label.
#[derive(Debug, Clone, PartialEq)]
pub struct Ribbon {
    /// Where it leaves its step's bar.
    pub from: Point,
    /// Where it ends, at its label.
    pub to: Point,
    /// How wide it is.
    pub width: f32,
    /// Its label.
    pub label: String,
    /// Whether its findings are untraced rather than dropped for a cause.
    pub untraced: bool,
    /// The pick a click on it makes.
    pub pick: Pick,
}

/// The findings that entered a bar from elsewhere than the step before it, drawn as a band from its
/// label up into that bar.
#[derive(Debug, Clone, PartialEq)]
pub struct Entry {
    /// Where it starts, at its label.
    pub from: Point,
    /// Where it enters the step's bar.
    pub to: Point,
    /// How wide it is.
    pub width: f32,
    /// Its label.
    pub label: String,
}

/// The posted findings with one outcome, a part of the posted bar with its label.
#[derive(Debug, Clone, PartialEq)]
pub struct Segment {
    /// Its part of the bar.
    pub bar: Rectangle,
    /// Where its label starts.
    pub label_at: Point,
    /// Its label.
    pub label: String,
    /// The outcome.
    pub outcome: String,
    /// The pick a click on it makes.
    pub pick: Pick,
}

/// Where a drawing of a flow puts each part, so a click finds the part under it.
#[derive(Debug, Clone, Default, PartialEq)]
pub struct Layout {
    /// Each step, then the posted findings.
    pub nodes: Vec<Node>,
    /// The drops.
    pub ribbons: Vec<Ribbon>,
    /// The posted findings, by outcome.
    pub segments: Vec<Segment>,
    /// The `−N more` of a step with more causes than are drawn.
    pub more: Vec<(Point, String)>,
    /// The findings that joined, drawn as a band up into the last step, and those posted on their
    /// own afterwards, up into the posted findings.
    pub entries: Vec<Entry>,
    /// The notes on a band, such as how many findings a rewording brought back.
    pub notes: Vec<(Point, String)>,
    /// The places where a click picks something, each with its pick.
    pub regions: Vec<(Rectangle, Pick)>,
}

/// Returns where a drawing of `flow` in `size` puts each part.
#[expect(
    clippy::cast_precision_loss,
    reason = "counts of findings are far below where an f32 loses whole numbers"
)]
pub fn layout(flow: &Flow, size: Size) -> Layout {
    let posted = flow.posted_count();
    let most = flow.steps.iter().map(|step| step.reached).max();
    let scale = MAIN / most.unwrap_or(0).max(posted).max(1) as f32;
    let tall = |count: usize| (count as f32 * scale).max(2.0);
    let columns = flow.steps.len();
    let gap = (size.width - LEFT - RIGHT).max(1.0) / columns.max(1) as f32;
    let x = |at: usize| LEFT + gap * at as f32;
    let mut drawn = Layout::default();
    for (at, step) in flow.steps.iter().enumerate() {
        drawn.nodes.push(Node {
            name: step.name.clone(),
            count: step.reached,
            bar: Rectangle::new(
                Point::new(x(at) - NODE / 2.0, TOP),
                Size::new(NODE, tall(step.reached)),
            ),
        });
        let next = flow
            .steps
            .get(at + 1)
            .map_or(posted, |next| next.reached)
            .min(step.reached);
        let mut y = TOP + next as f32 * scale;
        let sink_x = x(at) + gap * 0.3;
        for (place, bucket) in step.dropped.iter().take(CAUSES).enumerate() {
            let width = (bucket.count as f32 * scale).max(1.5);
            let to = Point::new(sink_x, TOP + MAIN + SINK + LINE * place as f32);
            let pick = Pick::Dropped {
                step: at,
                bucket: place,
            };
            drawn.ribbons.push(Ribbon {
                from: Point::new(x(at) + NODE / 2.0, y + width / 2.0),
                to,
                width,
                label: format!("−{} {}", bucket.count, bucket.name.replace(['_', '-'], " ")),
                untraced: bucket.name == UNTRACED,
                pick,
            });
            let area = Rectangle::new(
                Point::new(to.x - 4.0, to.y - LINE / 2.0),
                Size::new(gap * 0.68, LINE),
            );
            drawn.regions.push((area, pick));
            y += width;
        }
        let rest: usize = step
            .dropped
            .iter()
            .skip(CAUSES)
            .map(|bucket| bucket.count)
            .sum();
        if rest > 0 {
            let at_y = TOP + MAIN + SINK + LINE * CAUSES as f32;
            drawn
                .more
                .push((Point::new(sink_x, at_y), format!("−{rest} more")));
        }
    }
    joining(flow, &mut drawn, gap, scale);
    let end = x(columns);
    drawn.nodes.push(Node {
        name: "posted".to_owned(),
        count: posted,
        bar: Rectangle::new(
            Point::new(end - NODE / 2.0, TOP),
            Size::new(NODE, tall(posted)),
        ),
    });
    returning(flow, &mut drawn, gap, scale);
    let mut y = TOP;
    for (place, bucket) in flow.posted.iter().enumerate() {
        let height = tall(bucket.count);
        let bar = Rectangle::new(Point::new(end - NODE / 2.0, y), Size::new(NODE, height));
        let label_at = Point::new(
            end + NODE / 2.0 + 8.0,
            TOP + LINE / 2.0 + LINE * place as f32,
        );
        let pick = Pick::Posted(place);
        let area = Rectangle::new(
            Point::new(label_at.x - 2.0, label_at.y - LINE / 2.0),
            Size::new(RIGHT - NODE - 12.0, LINE),
        );
        drawn.regions.push((bar, pick));
        drawn.regions.push((area, pick));
        drawn.segments.push(Segment {
            bar,
            label_at,
            label: format!("{} {}", bucket.count, style::outcome_name(&bucket.name)),
            outcome: bucket.name.clone(),
            pick,
        });
        y += height;
    }
    drawn
}

/// Adds to `drawn` the band of the findings that joined the last step and the note of those a
/// rewording brought back, for a drawing whose columns are `gap` apart and whose bands are `scale`
/// high a finding.
#[expect(
    clippy::cast_precision_loss,
    reason = "counts of findings are far below where an f32 loses whole numbers"
)]
fn joining(flow: &Flow, drawn: &mut Layout, gap: f32, scale: f32) {
    if let Some(last) = drawn.nodes.last().map(|node| node.bar) {
        if flow.joined > 0 {
            let width = (flow.joined as f32 * scale).max(1.5);
            drawn.entries.push(Entry {
                from: Point::new(
                    last.x - gap * 0.25,
                    TOP + MAIN + SINK + LINE * (CAUSES + 1) as f32,
                ),
                to: Point::new(last.x, last.y + last.height - width / 2.0),
                width,
                label: format!("+{} joined", flow.joined),
            });
        }
        if flow.reworded > 0 {
            let at = Point::new(last.x - gap / 2.0, TOP + last.height + 8.0);
            drawn
                .notes
                .push((at, format!("{} reworded", flow.reworded)));
        }
    }
}

/// Adds to `drawn`, whose last bar is the posted findings', the band of those posted on their own
/// after a step dropped them, measured as in [`joining`].
#[expect(
    clippy::cast_precision_loss,
    reason = "counts of findings are far below where an f32 loses whole numbers"
)]
fn returning(flow: &Flow, drawn: &mut Layout, gap: f32, scale: f32) {
    let Some(posted) = drawn.nodes.last().map(|node| node.bar) else {
        return;
    };
    if flow.later > 0 {
        let width = (flow.later as f32 * scale).max(1.5);
        drawn.entries.push(Entry {
            from: Point::new(
                posted.x - gap * 0.02,
                TOP + MAIN + SINK + LINE * (CAUSES + 1) as f32,
            ),
            to: Point::new(posted.x, posted.y + posted.height - width / 2.0),
            width,
            label: format!("+{} brought back", flow.later),
        });
    }
}

/// Returns the pick of a click at `at` in `layout`.
pub fn hit(layout: &Layout, at: Point) -> Option<Pick> {
    layout
        .regions
        .iter()
        .find(|(area, _)| area.contains(at))
        .map(|(_, pick)| *pick)
}

/// Returns the color an outcome is drawn in, as [`style::outcome`] gives it.
pub fn tone(outcome: &str) -> Color {
    style::outcome(outcome)
}

/// Returns `flow` drawn, with the findings of `picked` listed under it; a click sends `pick`.
pub fn view<'a, M: Clone + 'a>(
    flow: &'a Flow,
    picked: Option<Pick>,
    pick: fn(Option<Pick>) -> M,
) -> Element<'a, M> {
    let drawing = iced::widget::canvas(Drawn { flow, picked, pick })
        .width(Length::Fill)
        .height(HEIGHT);
    let mut shown = Column::new().spacing(4).push(drawing);
    if let Some((step, bucket)) = picked.and_then(|found| flow.picked(found)) {
        let name = match picked {
            Some(Pick::Posted(_)) => style::outcome_name(&bucket.name).to_owned(),
            _ => bucket.name.replace(['_', '-'], " "),
        };
        let head = format!("{step} · {name} · {}", bucket.count);
        shown = shown.push(text(head).size(13).color(style::role(Role::Text)));
        for finding in &bucket.findings {
            let title = finding.title.clone().unwrap_or_else(|| finding.id.clone());
            let mut line = column![text(title).size(13).color(style::role(Role::Dim))];
            if let Some(run) = &finding.run {
                line = line.push(text(run.clone()).size(11).color(style::role(Role::Faint)));
            }
            shown = shown.push(line);
        }
        let unnamed = bucket.count.saturating_sub(bucket.findings.len());
        if unnamed > 0 {
            let said = format!("+{unnamed} not listed");
            shown = shown.push(text(said).size(11).color(style::role(Role::Faint)));
        }
    }
    shown.into()
}

/// Draws a flow and turns a click into a pick.
struct Drawn<'a, M> {
    flow: &'a Flow,
    picked: Option<Pick>,
    pick: fn(Option<Pick>) -> M,
}

impl<M> canvas::Program<M> for Drawn<'_, M> {
    /// The drop or outcome under the cursor.
    type State = Option<Pick>;

    fn update(
        &self,
        hovered: &mut Option<Pick>,
        event: &canvas::Event,
        bounds: Rectangle,
        cursor: mouse::Cursor,
    ) -> Option<canvas::Action<M>> {
        let under = cursor
            .position_in(bounds)
            .and_then(|at| hit(&layout(self.flow, bounds.size()), at));
        match event {
            iced::Event::Mouse(mouse::Event::ButtonPressed(mouse::Button::Left))
                if under.is_some() =>
            {
                let next = if under == self.picked { None } else { under };
                Some(canvas::Action::publish((self.pick)(next)).and_capture())
            }
            iced::Event::Mouse(mouse::Event::CursorMoved { .. }) if under != *hovered => {
                *hovered = under;
                Some(canvas::Action::request_redraw())
            }
            _ => None,
        }
    }

    fn mouse_interaction(
        &self,
        hovered: &Option<Pick>,
        _bounds: Rectangle,
        _cursor: mouse::Cursor,
    ) -> mouse::Interaction {
        if hovered.is_some() {
            mouse::Interaction::Pointer
        } else {
            mouse::Interaction::default()
        }
    }

    fn draw(
        &self,
        hovered: &Option<Pick>,
        renderer: &Renderer,
        _theme: &Theme,
        bounds: Rectangle,
        _cursor: mouse::Cursor,
    ) -> Vec<Geometry> {
        let mut frame = Frame::new(renderer, bounds.size());
        let drawn = layout(self.flow, bounds.size());
        let lit = |pick: Pick| Some(pick) == *hovered || Some(pick) == self.picked;
        for pair in drawn.nodes.windows(2) {
            let (from, to) = (&pair[0], &pair[1]);
            let carried = to.count.min(from.count);
            if carried == 0 {
                continue;
            }
            let height = (to.bar.height).min(from.bar.height);
            let band = Path::rectangle(
                Point::new(from.bar.x + NODE, TOP),
                Size::new(to.bar.x - from.bar.x - NODE, height),
            );
            frame.fill(&band, faded(style::role(Role::Faint), 0.35));
        }
        for ribbon in &drawn.ribbons {
            let bend = (ribbon.to.x - ribbon.from.x) * 0.6;
            let curve = Path::new(|path| {
                path.move_to(ribbon.from);
                path.bezier_curve_to(
                    Point::new(ribbon.from.x + bend, ribbon.from.y),
                    Point::new(ribbon.to.x - bend * 0.4, ribbon.to.y),
                    ribbon.to,
                );
            });
            let alpha = if lit(ribbon.pick) { 0.9 } else { 0.4 };
            let hue = if ribbon.untraced {
                style::role(Role::Faint)
            } else {
                style::color(Tone::Bad)
            };
            let stroke = Stroke::default()
                .with_width(ribbon.width)
                .with_color(faded(hue, alpha));
            frame.stroke(&curve, stroke);
            let at = Point::new(ribbon.to.x + 6.0, ribbon.to.y);
            let color = if lit(ribbon.pick) {
                style::role(Role::Text)
            } else {
                hue
            };
            write(&mut frame, &ribbon.label, at, Alignment::Left, color);
        }
        for (at, said) in &drawn.more {
            let at = Point::new(at.x + 6.0, at.y);
            write(
                &mut frame,
                said,
                at,
                Alignment::Left,
                style::role(Role::Faint),
            );
        }
        for node in &drawn.nodes {
            // Each step keeps the color it has on a pull request's page; `posted` stays dim.
            let color = style::step(&node.name);
            frame.fill_rectangle(node.bar.position(), node.bar.size(), color);
            let centre = node.bar.center_x();
            write(
                &mut frame,
                &node.name,
                Point::new(centre, 10.0),
                Alignment::Center,
                color,
            );
            let count = Text {
                size: 13.0.into(),
                ..label(
                    &node.count.to_string(),
                    Point::new(centre, 26.0),
                    Alignment::Center,
                    style::role(Role::Text),
                )
            };
            frame.fill_text(count);
        }
        for segment in &drawn.segments {
            let color = tone(&segment.outcome);
            let (at, size) = (segment.bar.position(), segment.bar.size());
            let size = Size::new(size.width, (size.height - GAP).max(1.0));
            frame.fill_rectangle(at, size, color);
            let key = Point::new(segment.label_at.x, segment.label_at.y - KEY / 2.0);
            frame.fill_rectangle(key, Size::new(KEY, KEY), color);
            let shown = style::role(if lit(segment.pick) {
                Role::Text
            } else {
                Role::Dim
            });
            write(
                &mut frame,
                &segment.label,
                Point::new(segment.label_at.x + KEY + 5.0, segment.label_at.y),
                Alignment::Left,
                shown,
            );
        }
        entering(&mut frame, &drawn);
        vec![frame.into_geometry()]
    }
}

/// Draws the findings that joined in `drawn` and its notes.
fn entering(frame: &mut Frame, drawn: &Layout) {
    for entry in &drawn.entries {
        let rise = (entry.to.y - entry.from.y) * 0.6;
        let curve = Path::new(|path| {
            path.move_to(entry.from);
            path.bezier_curve_to(
                Point::new(entry.from.x, entry.from.y + rise),
                Point::new(entry.to.x - 20.0, entry.to.y),
                entry.to,
            );
        });
        let stroke = Stroke::default()
            .with_width(entry.width)
            .with_color(faded(style::role(Role::Dim), 0.45));
        frame.stroke(&curve, stroke);
        write(
            frame,
            &entry.label,
            Point::new(entry.from.x - 6.0, entry.from.y),
            Alignment::Right,
            style::role(Role::Dim),
        );
    }
    for (at, said) in &drawn.notes {
        write(
            frame,
            &format!("↻ {said}"),
            *at,
            Alignment::Center,
            style::role(Role::Dim),
        );
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use oakdash_core::runs::{Cause, Example, FlowStep, Outcome, Posted};

    fn names(flow: &Flow) -> Vec<(&str, usize)> {
        flow.steps
            .iter()
            .map(|s| (s.name.as_str(), s.reached))
            .collect()
    }

    #[test]
    fn summed_flows_keep_their_order_counts_and_examples() {
        let example = Example {
            run: "runs/acme-widget-pr5/r3".to_owned(),
            id: "r3-2".to_owned(),
            title: None,
        };
        let flows = Flows {
            schema_version: 1,
            checked: None,
            merged: None,
            runs: 2,
            repos: vec!["acme/widget".to_owned()],
            order: vec!["samples".to_owned(), "curator".to_owned()],
            steps: vec![
                FlowStep {
                    step: "samples".to_owned(),
                    reached: 6,
                    dropped: vec![],
                },
                FlowStep {
                    step: "curator".to_owned(),
                    reached: 6,
                    dropped: vec![Cause {
                        cause: "duplicate".to_owned(),
                        count: 4,
                        examples: vec![example],
                    }],
                },
            ],
            joined: 1,
            later: 0,
            apart: 0,
            recipes: vec![],
            posted: Posted {
                count: 2,
                outcomes: vec![Outcome {
                    outcome: UNREAD.to_owned(),
                    count: 2,
                    examples: vec![],
                }],
            },
        };
        let flow = of_flows(&flows);
        assert_eq!(names(&flow), [("samples", 6), ("curator", 6)]);
        let duplicate = &flow.steps[1].dropped[0];
        assert_eq!((duplicate.count, duplicate.findings.len()), (4, 1));
        assert_eq!(
            duplicate.findings[0].run.as_deref(),
            Some("runs/acme-widget-pr5/r3")
        );
        assert_eq!((flow.posted_count(), flow.joined), (2, 1));
    }

    /// A step's name, how many reached it, and each cause it dropped findings for with how many.
    type Reached<'a> = (&'a str, u32, &'a [(&'a str, u32)]);

    fn flows(steps: &[Reached], joined: u32, posted: u32) -> Flows {
        Flows {
            schema_version: 1,
            checked: None,
            merged: None,
            runs: 1,
            repos: vec![],
            order: steps
                .iter()
                .map(|(step, _, _)| (*step).to_owned())
                .collect(),
            steps: steps
                .iter()
                .map(|&(step, reached, dropped)| FlowStep {
                    step: step.to_owned(),
                    reached,
                    dropped: dropped
                        .iter()
                        .map(|&(cause, count)| Cause {
                            cause: cause.to_owned(),
                            count,
                            examples: vec![],
                        })
                        .collect(),
                })
                .collect(),
            joined,
            later: 0,
            apart: 0,
            recipes: vec![],
            posted: Posted {
                count: posted,
                outcomes: vec![Outcome {
                    outcome: UNREAD.to_owned(),
                    count: posted,
                    examples: vec![],
                }],
            },
        }
    }

    fn drops(step: &Step) -> Vec<(&str, usize)> {
        step.dropped
            .iter()
            .map(|b| (b.name.as_str(), b.count))
            .collect()
    }

    #[test]
    fn a_rewording_is_told_on_the_band_not_drawn_as_a_step() {
        let flow = of_flows(&flows(
            &[
                ("crosscheck", 5, &[("refuted", 1)]),
                (REWRITE, 2, &[]),
                ("final", 6, &[]),
            ],
            2,
            6,
        ));
        assert_eq!(names(&flow), [("crosscheck", 5), ("final", 6)]);
        assert_eq!(flow.reworded, 2);
        assert_eq!(drops(&flow.steps[0]), [("refuted", 1)]);
    }

    #[test]
    fn findings_brought_back_enter_the_posted_ones_and_not_the_last_step() {
        let mut found = flows(
            &[("curator", 5, &[("covered", 3)]), ("final", 2, &[])],
            0,
            4,
        );
        found.later = 2;
        let flow = of_flows(&found);
        assert_eq!(drops(&flow.steps[0]), [("covered", 3)]);
        assert_eq!(drops(&flow.steps[1]), []);
        let drawn = layout(&flow, Size::new(900.0, HEIGHT));
        assert_eq!(drawn.entries[0].label, "+2 brought back");
    }

    #[test]
    fn findings_a_step_neither_passed_on_nor_dropped_are_untraced() {
        let flow = of_flows(&flows(
            &[
                ("samples", 10, &[]),
                ("curator", 9, &[("duplicate", 3)]),
                ("final", 4, &[]),
            ],
            1,
            4,
        ));
        assert_eq!(drops(&flow.steps[0]), [(UNTRACED, 1)]);
        // The final step's 4 include the 1 that joined there, so the curator passed on only 3.
        assert_eq!(drops(&flow.steps[1]), [("duplicate", 3), (UNTRACED, 3)]);
        assert_eq!(drops(&flow.steps[2]), []);
    }

    #[test]
    fn a_click_on_a_drop_or_an_outcome_picks_it_and_elsewhere_nothing() {
        let mut summed = flows(
            &[
                ("samples", 6, &[]),
                ("curator", 6, &[("duplicate", 2), (UNSTATED, 1)]),
                ("verify", 3, &[("refuted", 1)]),
                ("final", 2, &[]),
            ],
            0,
            2,
        );
        summed.posted.outcomes[0].count = 1;
        summed.posted.outcomes.insert(
            0,
            Outcome {
                outcome: "resolved".to_owned(),
                count: 1,
                examples: vec![],
            },
        );
        let flow = of_flows(&summed);
        let drawn = layout(&flow, Size::new(1000.0, HEIGHT));
        let centre = |pick: Pick| {
            let (area, _) = drawn
                .regions
                .iter()
                .find(|(_, found)| *found == pick)
                .unwrap();
            area.center()
        };
        let duplicate = Pick::Dropped { step: 1, bucket: 0 };
        assert_eq!(hit(&drawn, centre(duplicate)), Some(duplicate));
        assert_eq!(hit(&drawn, centre(Pick::Posted(1))), Some(Pick::Posted(1)));
        assert_eq!(hit(&drawn, Point::new(1.0, 1.0)), None);
        let (step, bucket) = flow.picked(duplicate).unwrap();
        assert_eq!((step, bucket.count), ("curator", 2));
        assert_eq!(flow.picked(Pick::Posted(0)).unwrap().0, "posted");
        assert_eq!(flow.picked(Pick::Posted(9)), None);
    }

    #[test]
    fn the_findings_that_joined_enter_the_last_step_from_below() {
        let flow = of_flows(&flows(
            &[("samples", 4, &[]), (REWRITE, 1, &[]), ("final", 6, &[])],
            2,
            6,
        ));
        let drawn = layout(&flow, Size::new(1000.0, HEIGHT));
        let [joined] = drawn.entries.as_slice() else {
            panic!("one entry expected: {:?}", drawn.entries);
        };
        let last = &drawn.nodes[1].bar;
        assert_eq!(joined.label, "+2 joined");
        assert!((joined.to.x - last.x).abs() < 0.01);
        assert!(joined.to.y > last.y && joined.to.y <= last.y + last.height);
        assert!(joined.from.y > last.y + last.height);
        assert_eq!(drawn.notes.len(), 1);
        assert_eq!(drawn.notes[0].1, "1 reworded");
    }

    #[test]
    fn no_findings_make_an_empty_flow() {
        let mut none = flows(&[], 0, 0);
        none.posted.outcomes.clear();
        assert!(of_flows(&none).is_empty());
    }
}
