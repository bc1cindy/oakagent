//! Who a pull request's missing ACK waits on, as oakagent names it for each reason.

use std::collections::BTreeMap;

use oakdash_core::PrNumber;
pub use oakdash_core::reviews::Party;
use oakdash_core::reviews::{Review, Reviews};

/// Returns who acts next on `reason`, as `parties` names it; a reason it does not name is
/// oakagent's, as from an oakagent that names none.
fn party(parties: &BTreeMap<String, Party>, reason: &str) -> Party {
    parties.get(reason).copied().unwrap_or(Party::Agent)
}

/// Returns where `party` stands among those nearest to acting: the operator, the author, time,
/// then oakagent. `Party::Never` comes before all: no one acting on another reason brings the
/// ACK. The operator comes next, since no other party's step ends the operator's reason.
const fn rank(party: Party) -> u8 {
    match party {
        Party::Never => 0,
        Party::Operator => 1,
        Party::Author => 2,
        Party::Time => 3,
        Party::Agent => 4,
    }
}

/// Returns who `review`'s missing ACK waits on first, with the reasons it has to settle. `None`
/// when nothing waits: the ACK went out at the head, or no tick said why.
pub fn waiting(review: &Review) -> Option<(Party, Vec<&str>)> {
    let wait = review.ack_wait.as_ref()?;
    let (party, why, _) = nearest(&wait.reasons, &wait.party)?;
    Some((party, why))
}

/// Returns the party `reasons` wait on first, its reasons, and the reasons of every other party;
/// `None` without reasons.
fn nearest<'a>(
    reasons: &'a [String],
    parties: &BTreeMap<String, Party>,
) -> Option<(Party, Vec<&'a str>, Vec<&'a str>)> {
    let first = reasons
        .iter()
        .map(|reason| party(parties, reason))
        .min_by_key(|found| rank(*found))?;
    let (theirs, beside) = reasons
        .iter()
        .map(String::as_str)
        .partition(|reason| party(parties, reason) == first);
    Some((first, theirs, beside))
}

/// One pull request whose ACK waits, as the pages that show waits read it.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Wait<'a> {
    /// Who has to act first.
    pub party: Party,
    /// The reasons that party has to settle.
    pub why: Vec<&'a str>,
    /// The reasons other parties have to settle before the ACK goes out.
    pub beside: Vec<&'a str>,
    /// The repository, `owner/name`.
    pub repo: Option<&'a str>,
    /// The pull request.
    pub number: Option<PrNumber>,
    /// The head the reasons are about.
    pub head: Option<&'a str>,
}

impl<'a> Wait<'a> {
    /// Returns every reason the ACK waits on, the first party's first.
    pub fn reasons(&self) -> impl Iterator<Item = &'a str> + '_ {
        self.why.iter().chain(&self.beside).copied()
    }
}

/// Returns every ACK wait `reviews` holds about a head still queued: from `ack_waits`, a wait
/// without reasons being oakagent's, or from each listed review when an older oakagent gives no
/// `ack_waits`. A wait oakagent marks as not current is about a head the author already replaced,
/// so it is left out.
pub fn waits(reviews: &Reviews) -> Vec<Wait<'_>> {
    let Some(listed) = &reviews.ack_waits else {
        return reviews
            .reviews
            .iter()
            .filter_map(|review| {
                let wait = review.ack_wait.as_ref()?;
                let (party, why, beside) = nearest(&wait.reasons, &wait.party)?;
                Some(Wait {
                    party,
                    why,
                    beside,
                    repo: review.repo.as_deref(),
                    number: review.number,
                    head: wait.head.as_deref(),
                })
            })
            .collect();
    };
    listed
        .iter()
        .filter(|wait| wait.current != Some(false))
        .map(|wait| {
            let (party, why, beside) = nearest(&wait.reasons, &wait.party).unwrap_or_default();
            Wait {
                party,
                why,
                beside,
                repo: wait.repo.as_deref(),
                number: wait.number,
                head: wait.head.as_deref(),
            }
        })
        .collect()
}

#[cfg(test)]
mod tests {
    use super::*;

    fn review(reasons: &str, party: &str) -> Review {
        serde_json::from_str(&format!(
            r#"{{"repo": "acme/widget", "number": 1, "failures": 0, "ack": null,
                "ack_wait": {{"head": "1111111", "reasons": {reasons}, "party": {party}}}}}"#
        ))
        .unwrap()
    }

    #[test]
    fn the_party_nearest_to_acting_leads_with_only_its_reasons() {
        let found = review(
            r#"["head not quiet yet", "1 review point open", "decisions not checked yet"]"#,
            r#"{"head not quiet yet": "time", "1 review point open": "author",
                "decisions not checked yet": "agent"}"#,
        );
        assert_eq!(
            waiting(&found),
            Some((Party::Author, vec!["1 review point open"]))
        );
    }

    #[test]
    fn a_reason_without_a_known_party_is_oakagents() {
        let older = review(r#"["head not quiet yet"]"#, "{}");
        assert_eq!(
            waiting(&older),
            Some((Party::Agent, vec!["head not quiet yet"]))
        );
        let later = review(r#"["x"]"#, r#"{"x": "someone"}"#);
        assert_eq!(waiting(&later), Some((Party::Agent, vec!["x"])));
        assert_eq!(waiting(&review("[]", "{}")), None);
    }

    #[test]
    fn every_listed_wait_appears_and_older_reviews_stand_in_without_them() {
        let listed: Reviews = serde_json::from_str(
            r#"{"schema_version": 1, "reviews": [], "ack_waits": [
                {"repo": "acme/widget", "number": 2, "head": "a", "at": null,
                 "reasons": ["head not quiet yet"], "party": {"head not quiet yet": "time"}},
                {"repo": "acme/widget", "number": 3, "head": "b", "at": null, "reasons": []}]}"#,
        )
        .unwrap();
        let found: Vec<_> = waits(&listed)
            .into_iter()
            .map(|wait| (wait.number.unwrap().0, wait.party))
            .collect();
        assert_eq!(found, [(2, Party::Time), (3, Party::Agent)]);
        let older: Reviews = serde_json::from_str(
            r#"{"schema_version": 1, "reviews": [{"repo": "acme/widget", "number": 4,
                "failures": 0, "ack_wait": {"reasons": ["the bot opened this pull request"],
                "party": {"the bot opened this pull request": "never"}}}]}"#,
        )
        .unwrap();
        let found = waits(&older);
        assert_eq!((found.len(), found[0].party), (1, Party::Never));
    }

    #[test]
    fn a_reason_on_the_operator_leads_the_author_and_oakagent() {
        let found = review(
            r#"["1 review point open", "an entry point needs watching", "head not quiet yet"]"#,
            r#"{"1 review point open": "author", "an entry point needs watching": "operator",
                "head not quiet yet": "time"}"#,
        );
        assert_eq!(
            waiting(&found),
            Some((Party::Operator, vec!["an entry point needs watching"]))
        );
    }

    #[test]
    fn a_wait_that_never_ends_is_nobodys_whatever_else_it_waits_on() {
        let found = review(
            r#"["the bot opened this pull request", "1 review point open"]"#,
            r#"{"the bot opened this pull request": "never", "1 review point open": "author"}"#,
        );
        assert_eq!(
            waiting(&found),
            Some((Party::Never, vec!["the bot opened this pull request"]))
        );
    }

    #[test]
    fn a_wait_keeps_the_reasons_of_the_other_parties_and_drops_an_earlier_head() {
        let listed: Reviews = serde_json::from_str(
            r#"{"schema_version": 1, "reviews": [], "ack_waits": [
                {"repo": "acme/widget", "number": 2, "head": "a", "current": true,
                 "reasons": ["head not quiet yet", "1 review point open"],
                 "party": {"head not quiet yet": "time", "1 review point open": "author"}},
                {"repo": "acme/widget", "number": 3, "head": "b", "current": false,
                 "reasons": ["1 review point open"],
                 "party": {"1 review point open": "author"}}]}"#,
        )
        .unwrap();
        let found = waits(&listed);
        assert_eq!(found.len(), 1);
        assert_eq!(
            found[0].reasons().collect::<Vec<_>>(),
            ["1 review point open", "head not quiet yet"]
        );
    }
}
