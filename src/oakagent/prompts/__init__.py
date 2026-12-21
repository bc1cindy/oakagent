"""Stage contracts and kickoff messages shipped as package data."""

from oakagent.basis.prompts import Prompts
from oakagent.prompts import stages
from oakagent.prompts.stages import Recipe

# The prompts a commit's samples are made with.
GENERATION = frozenset(
    prompt
    for stage in stages.declared()
    if stage.recipe is Recipe.GENERATION
    for prompt in stage.prompts()
)

loader = Prompts(__name__)
configure = loader.configure
contract = loader.contract
message = loader.message
language = loader.language
languages = loader.languages
names = loader.names
digest = loader.digest
schema = loader.schema
