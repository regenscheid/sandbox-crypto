# SPDX-License-Identifier: MIT
"""Prompt versions name exact text, and run records keep pins of what a run was given."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import re
from collections.abc import Sequence
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import cast

import pytest

from sandbox_science.contracts import ErrorKind, ExecutionContext
from sandbox_science.orchestrator import cli, notices
from sandbox_science.orchestrator.consistency.controller import AUTHOR_SPECS
from sandbox_science.orchestrator.consistency.prompt_bundle import PURPOSE as REVIEWER_PURPOSE
from sandbox_science.orchestrator.consistency.rubric import (
    BUDGET,
    BUDGET_VERSION,
    RECHECK,
    RECHECK_VERSION,
    RUBRIC,
    RUBRIC_VERSION,
)
from sandbox_science.orchestrator.context.history.tool import SPECS as HISTORY_SPECS
from sandbox_science.orchestrator.delegation.prompt import (
    CHECK_PROMPT,
    CHECK_VERSION,
    TASK_PROMPT,
    TASK_VERSION,
)
from sandbox_science.orchestrator.delegation.prompt import NO_CONNECTORS as DELEGATED_NO_CONNECTORS
from sandbox_science.orchestrator.documents import DocumentStore, DocumentTool
from sandbox_science.orchestrator.documents.annotation_tools import SPECS as ANNOTATION_SPECS
from sandbox_science.orchestrator.harness import save
from sandbox_science.orchestrator.hooks import TurnHook
from sandbox_science.orchestrator.jobs import WATCHER_PROMPT
from sandbox_science.orchestrator.ledger.tool import PROPOSALS
from sandbox_science.orchestrator.loop import MAIN_VERSION, NO_CONNECTORS, SYSTEM_PROMPT, run_task
from sandbox_science.orchestrator.memory_prompt import (
    REVIEWER_FRAMING,
    REVIEWER_VERSION,
    RUN_FRAMING,
    RUN_VERSION,
    WATCHER_FRAMING,
    WATCHER_VERSION,
)
from sandbox_science.orchestrator.model import (
    Message,
    ModelError,
    ModelTurn,
    ScriptedModel,
    ToolSpec,
)
from sandbox_science.orchestrator.notices import FRAMINGS, PLANS, PLANS_HELD, PLANS_WENT_ON
from sandbox_science.orchestrator.plan_tools import GUIDANCE, GUIDANCE_VERSION, PLAN_OPEN, PlanTools
from sandbox_science.orchestrator.projects import ProjectStore, RunRecord
from sandbox_science.orchestrator.prompts import PromptPins, Section, assemble, pin_tools
from sandbox_science.orchestrator.provision import PROVISION
from sandbox_science.orchestrator.session_plans import SessionPlans
from sandbox_science.orchestrator.skills.derive import PROMPT as PASS_PROMPT
from sandbox_science.orchestrator.skills.derive import VERSION as PASS_VERSION
from sandbox_science.orchestrator.skills.index import FRAMING as SKILLS_FRAMING
from sandbox_science.orchestrator.skills.index import FRAMING_VERSION as SKILLS_VERSION
from sandbox_science.orchestrator.standing import DELEGATED as STANDING_DELEGATED
from sandbox_science.orchestrator.standing import MAIN as STANDING_MAIN
from sandbox_science.orchestrator.stock_prompts import TEMPLATE_IDS, select_template
from sandbox_science.orchestrator.tools import (
    ADMIT_HOSTS,
    CELL_TIME,
    PDF_SPECS,
    SAGE,
    SPECS,
    Toolbox,
    mcp_tools_spec,
)
from sandbox_science.orchestrator.watcher_prompt import PROMPT_VERSION
from sandbox_science.orchestrator.worker_client import WorkerAPIError, WorkerClient

CONTEXT = ExecutionContext(project_id="p", session_id="s", environment_id="env")
HOSTILE = "Authorization: Bearer test-secret-prompt-not-a-credential"

# Each installed version and the SHA-256 of its UTF-8 text. Changing a text means a new
# version: add it here, and keep the old version's entry for its records.
GOLDEN = {
    "sandbox-main-29": ("2d2f3aed6ccaeb481945ac61f610d12015c995a06af40dd0a8c86ca9fd54e697"),
    "sandbox-main-28": ("2c295457e49ea9102a33b24027fe02db8ae47e0e6660e52a251c00891fb869c2"),
    "sandbox-main-27": ("83bd8ff2217b695211091d46eed30cf4d54101caac1662e6a63096a88d28812d"),
    "sandbox-main-26": "67c3344d121d550cafa95e33c6247f73746178c688192a4e3a9b3094be8a73f0",
    "sandbox-main-25": "7c42ddd8d6b4b14bed1ad07877af37f1a6ed900c76b7ad79ba09b209fc4494d1",
    "sandbox-main-24": "e07e265d62d1e6edc64d36aac402ba809b4a8948b71be454838e3c8c652e95ec",
    "sandbox-main-23": "b8d82cbed2fca2ef5846c644c9a3c7149ddf3dcb4b41d05a8c5b82440e1dc2d7",
    "sandbox-main-22": "7369664e75e0d1a3586e52cd154bd31861074be29200384389116a22b9f501f1",
    "sandbox-main-21": "ca636732c6ae4cf804d66b4c8fcae41868911f71fb02b66f7aa5dbc47695fbe4",
    "sandbox-delegated-task-27": (
        "1a64f3440ea8ab2888a0c4a7df1c19dbd060be7daacb77a67d2d2662e284f733"
    ),
    "sandbox-delegated-task-26": (
        "fe51eb7f64b74eb53f81af67018f675d295fc9b82a5bc3cde1e1d88c18c5d7dc"
    ),
    "sandbox-delegated-task-25": "3584a705bebe793b97bcf7a4e131b6653c38380f0bfc0ba3ced7a1c35763e4e7",
    "sandbox-delegated-task-24": "ce6e866ff7f6913208fd02b289dce058e47f0bf7b5b33f403af862bf88c87c27",
    "sandbox-delegated-task-23": "5c562cbeeb29c472f6c88d480011e7e83b50cc9ce0b2494b0a99d17550911951",
    "sandbox-delegated-task-22": "5dd3211a400ef077310cd82051001253cf985483d9dfcc144c29bbf9adc6169a",
    "sandbox-delegated-check-21": (
        "b6e9b57e10c7d3a2d9fe3641d6df192e359ebf1089fa529ce1f17377647bd8c6"
    ),
    "sandbox-delegated-check-20": (
        "4d5831c3a2fb2d9e61f12cd7908721146e2ff9e0ac7636ee098e9a735ac06df4"
    ),
    "sandbox-delegated-check-19": (
        "4162cca75e6a2ae374ee43c26fc9aad03e578f3a6510db161efd764502e4b08a"
    ),
    "sandbox-delegated-check-18": (
        "400ffa03def21c6e801127b56369cade107236ae6e0b335409ac6fb5f805d1e5"
    ),
    "sandbox-delegated-check-17": (
        "f564ab19247381185edba3377e97fdcec55de4e875010d61377cbc7dde7af39f"
    ),
    "sandbox-no-connectors-1": "46aa69ad48505a7d686cdd3acb1e1b3f8b4752c49c1e3ffc6487df28cc8ec7ea",
    "sandbox-delegated-no-connectors-1": (
        "0292b9b4ed5e73aa09a518b8e72b8314f14960fb9982573fdae37f52c85c5407"
    ),
    "sandbox-main-20": "95ddb8d6130651b7bd01c68abe09c5b22b3eef104ed60d51ae76fc1590630303",
    "sandbox-delegated-task-21": "21b4fd679cbe45c2696d33e5f7d98d0711ae101b82432c5f904b15bb0ba4d6f5",
    "sandbox-delegated-check-16": (
        "7eb1ee655c907708a71f0f9b7b86cc3aca165706d3b76d537d4f30d204efab1e"
    ),
    "sandbox-main-plan-11": ("012d0515d18594680b763673b887a8fa180681e18047bc5596d930508d882c4b"),
    "sandbox-main-plan-10": ("71ed7a43a278b651af9081f11298349ae3e8fba0f8753c590ebbb1a2bfe89d69"),
    "sandbox-main-plan-9": "e4be0b510b6f5810ac2d4f06fd0b7e2b28a656ccb2cda2031123aca300337a9b",
    "sandbox-main-plan-8": "721ca6fd047dbd108b8807967d2f343037b4ea3a75b3f9b78a2be66849b7c5ca",
    "sandbox-main-plan-7": "9b471d3bcf1d3eb6c535d26c597a9e5b6a3c60a8dfbce5d5199827f337992d4b",
    "sandbox-main-plan-6": "bbeb281a4ce99d2dad42512f36f2d5e1c09737a9fa4f9b25d0ed80556b175af6",
    "sandbox-main-plan-5": "954a6c5b84763c33ac2ebee443a779fdf41a4dbca2ce86ad06f47bcad91f3c20",
    "sandbox-main-plan-4": "e13f0e1b551660bce8a6aa77b4a4e1633ce6b6b783c25242e5dee376a2895317",
    "sandbox-main-19": "74e546698352d3cb2ae235e460d55442ca02259c9cb2a504adbf03d3973f8bbe",
    "sandbox-delegated-task-20": "ad91ac981e56fe6d8316ec44504194103f02879d0a46a44ae6a95c26b9e3d572",
    "sandbox-delegated-check-15": (
        "fc99960572d04e165c8fefa899c3b5356f6a072e136c77f6096cf5d54ecd9a11"
    ),
    "sandbox-delegated-task-19": "04c765c8c6bc821d8fa193981c1e880387360c5f980c8ce99feaecc8eab5a608",
    "sandbox-delegated-task-18": "79475b306ebb52f2567368dc1667af844a026395451a4a7d46d0e64360a8b220",
    "sandbox-delegated-task-17": "88951b020a690c47b379833f454f27dc661f1336c603be2311befca42dfbcfc7",
    "sandbox-main-18": "22e826b62aeea833f17d60b81df71da7cce20962825137aec955d1577e2270f8",
    "sandbox-delegated-task-16": "14d76afa16bd7619b4cc741d1d5a1867455f4155d232a924a893a02950da1440",
    "sandbox-main-17": "e561ed7a48219b4f77e36f1aef66fff91470eee6a25e1209872a34f48b913a03",
    "sandbox-delegated-check-14": (
        "bfdcf6ddb5c617e0ed8e57be6b487eee00ff83b634db256a134ca49a4c11728f"
    ),
    "sandbox-delegated-task-15": "7d4103e50fed2edab8d374551b316ea5a210e4d2f277c24af3c0edc609956c73",
    "sandbox-reviewer-purpose-1": (
        "4f5db2eae8a280b2143acc04406570ee23c04cb6578ddd488755d962fb16ec6e"
    ),
    "sandbox-memory-run-2": "c867f955b0a7f7cd8afd5cd2a8d7be993ec43cd9972643518dd71b27c647ee40",
    "sandbox-memory-reviewer-2": (
        "c06234678fe2609a96d97ba8ab39a15121085ba9befbcca14c02ce350f3e75d1"
    ),
    "sandbox-memory-watcher-2": (
        "218f07632d937043a15ec3410890db954f77ca5152fc4867cbd7ca8493926964"
    ),
    "sandbox-main-16": "9f5b5ad89971ca327f50e2339d47f8738ad7dd866b781303d4118c57e6f08f3a",
    "sandbox-main-15": "af20158edc4af5d4ad4930e869fe63e50f2ddaf9111faa51e08e9a0d50eff240",
    "sandbox-delegated-check-13": (
        "a37f12e337620c81928a5203073b1d6656c6ed713b110528b165d91c1e38960f"
    ),
    "sandbox-delegated-task-13": "5100c90d70c6c6d7874f802f7117f655943073b896ad6f568702d0849223bf20",
    "sandbox-delegated-task-14": "282c8f5ce712c22144077103fc20efa141eedb9ed1185284f77ee0713231d5e1",
    "sandbox-delegated-check-12": (
        "d7aedb60054af516dbcf4d434c40316b54417a3550856bfb5745f39aa1bc7c19"
    ),
    "sandbox-delegated-task-12": "dbc6ffade88a1a97f17fa76cbf4b8cf567aedb89c2365628d78b1c973c62dc23",
    "sandbox-main-14": "2e7fb45eafdd59d481bbbe05b9180117d1f2778fbce6772200773690e0c5e8d2",
    "sandbox-delegated-check-11": (
        "5b889a336e9bac771e63eedfdfc0cef5c1c5c6144bb3a3bd0c1fc1642628aad6"
    ),
    "sandbox-delegated-task-11": "32813ebc1a6b0724e242ace6a78e7e5708c070a1518014493f1c507759f8229c",
    "sandbox-main-13": "f711149fab6e3794b8dc812d2b5cc045b586f75f0402d82e920f899c27c4c3d6",
    "sandbox-delegated-check-10": (
        "7a7a25a2f16db7fd2b1aa785fb4a16311a94298eaed54559fe079495e71a155b"
    ),
    "sandbox-delegated-task-10": "a841796e6f7c045fd406db57b271a91d4df3fc5ccfc30d3f4542235c985396da",
    "sandbox-main-12": "6da989a0f7f7fb55760bda37ab9cdb554c9c19a9e316f2ce0528afec12aacd19",
    "sandbox-delegated-check-9": "35de7e126f4daf28e92c08248ea66ba4feeac529955e10da77ee9e738dd7e489",
    "sandbox-delegated-task-9": "70e83d0cf1f6f803b862cf773d3c35f1d67a390391ab0419ade26836989f7ee1",
    "sandbox-main-11": "f67fd27c0f4937b2e370bb07563ac8aa6d41089f8307e61f5f32e505093d057c",
    "sandbox-main-10": "e8b5e21ed6aa88254c3b40661874fea44954d4c4d4ef7d577c198ee4419f5f23",
    "sandbox-main-plan-3": "6b150573a6436953255a639e0535664f23d8ca0af72fdb476593de29cb434ff8",
    "sandbox-main-plan-2": "768cd18b5403bf7d316a60eb89ca100ba270ec29f5195343baf41d0d55a301df",
    "sandbox-stock-intake-2": "2bdb3f65587f99c7f78555349196c27f7bb2cbe1429b0adebb3ca549e93e6572",
    "sandbox-stock-experiment-2": (
        "2de1561e772650fc64280da0aaf60b650eab5063526416a6635fd51c2f8a50dd"
    ),
    "sandbox-stock-report-2": "c612dd1f37614dc0ea8e317b2ade2f320ec79bc327604b01ff0cbe59f1a7e63f",
    "sandbox-main-9": "6ad2ced30036974bde1ecfc642f56c6eca32d3149652563c702b4bbc8e59f2d6",
    "sandbox-main-plan-1": "efb031b0fab2b9855dc3c9adcb869108dd835b725f878b977eec9ba118feb866",
    "sandbox-stock-intake-1": "e846770bc153995c6da1c87cca1913400d0008f3983361246d04d9b9a94f45ab",
    "sandbox-stock-literature-2": (
        "ccdebe03645b7ec025486235bfe08ccfebd37f0fbd84d2f28405be6b0aa7e565"
    ),
    "sandbox-stock-experiment-1": (
        "7a13ddca7cd62c11d9baf11c61a3c642ad89db29c2c25d0375c18aaa7b37ae40"
    ),
    "sandbox-stock-proof-audit-1": (
        "8c1d68c6b70afdc772a187eef7fefc1bd188e3bc40cd7e81908804cb0f55225d"
    ),
    "sandbox-stock-report-1": "e90c5ffdef09050bd3362e6077efe37965ee5a5f0e25fd33fd888a68f9d7dce7",
    "sandbox-notice-requests-1": "735a675d32ae12bd4cbeaf5e7189dc83181e2aac28501f14f3612a855c87958d",
    "sandbox-notice-jobs-1": "834393d48266ca1af8f6c676c6dfeee0892a50c3ec312e658e93268973e5449a",
    "sandbox-notice-jobs-attached-1": (
        "962543a55f349e3fab95b93c92e0a765c03933193b4e1be7fa70b92032e20f67"
    ),
    "sandbox-notice-plans-3": "152c14ffcca2d5bb041dcf653f66d2748904bdcc5c6b1619b49031b8e78df58b",
    "sandbox-notice-plans-went-on-1": (
        "d06fc2a414aa2d59f001fa65299e142d358b9ffd0cd6eae6e716acacbe7f3ea7"
    ),
    "sandbox-notice-plans-held-1": (
        "1a46492012336b8ee8a11a5ae63337c5429f8de219f657f10d652f4d49e32eee"
    ),
    "sandbox-notice-plans-2": "48d64155cc1079258c772e77813f38de9a75c445fe7a39f4f4f4fa8fef6bf0d0",
    "sandbox-notice-plans-1": "4257527cd034fa0bc91f2fe0939af3ff63e2d28fddd04dfb438d39a94e30d00b",
    "sandbox-notice-review-findings-1": (
        "d9fe98f7e1b697bb2d3264496fd601484a9dbce030d3fd0985e049aabd9e67a1"
    ),
    "sandbox-notice-review-findings-2": (
        "9e4659970a1e74fe7bedc00b01ee88617d668680ed96723dbcfb90495a790207"
    ),
    "sandbox-notice-review-findings-3": (
        "c4d88b09dccc38dc909f232d35e35ccacd505a9bbd0e521b3f73dace169aa1b9"
    ),
    "sandbox-notice-review-counts-3": (
        "dfe8661e41ed5d39580aa412d49c6e115480bb04e4d468affe2d6d4f5edc8c64"
    ),
    "sandbox-notice-review-challenged-1": (
        "11b7df629d84233aae8275c05199f83db8d5f4f94b75517e4b77065b759ec47c"
    ),
    "sandbox-notice-review-counts-2": (
        "37d2f85e902081c4fc1623d53bfe31a9b7443f88352d655fa8e50de424f5763e"
    ),
    "sandbox-notice-math-1": "c65c1f751f7b2928f15f0d846b816e2287eeb3ddd63fa63ad083226fe0cf19c9",
    "sandbox-notice-figure-1": "5e11eb9abf4032fe9f65fb9ba465564ce19c6074f99e69b7edbe485df51b970d",
    "sandbox-notice-chat-figures-1": (
        "33f72a68091eeac5160c336a2681cb596d9f19c97aaf39ea0b2fdcc47c5d0a96"
    ),
    "sandbox-kernels-1": "a0211d3dbc39708fdf924610123e76f5cb70c5c25d888c29188d858b594733d9",
    "sandbox-notice-delegations-2": (
        "c5205b989bf47c287caabdd8f9b7c3c8a7190be02ab1cabfc53631e904c1157a"
    ),
    "sandbox-notice-delegations-attached-1": (
        "c1be06fbad94b08b6eceb24ac20ed31ad2f77b7664c262cd06c623fe99c7407e"
    ),
    "sandbox-notice-delegations-running-2": (
        "c9a8bab83313d421f56598703924f57397727a0983b4c9156bcff6df39a9970a"
    ),
    # Retired 2026-11-03 with the one correction (PD-18): kept for the records that pin it.
    "sandbox-notice-outcome-correction-1": (
        "4d308ab03dd3549555c60202b1690a59e7025667f6189cdb5abb4aa25cf6eae1"
    ),
    "sandbox-delegated-check-8": "1911d9d5cf0036fe6d952132042f96124e0845bde8271078eb65c5960b655a78",
    "sandbox-delegated-task-8": "0928db5b6b9d08a097dd67464f69ff56eae48890d32f982dd2e516d71ae157fc",
    "sandbox-job-watcher-1": "4b545fe81e35622bf1b894c435833d78fb122116f9364d429b21c6c3551e1ab1",
    "sandbox-consistency-17": "5c15e23341d0c626669d72bd467bc8dee52d73274cbd4a4e30b1a90c4a824e5e",
    "sandbox-consistency-16": "18b910d7651222f83b5e5483e7dd16f45c4577a88b5744c0d90fcc277e1eab9a",
    "sandbox-consistency-15": "0d4f4eade0212b129eb5afcffb2c92d8449c8a117ab16dbfc5fa5b4190bdba41",
    "sandbox-consistency-14": "2f7d84f5144eca7adc0241731ac6f52e409ab58571918775d62e7ed1cd81a6ea",
    "sandbox-consistency-13": "4da258685102b66153a6758494c019f8c8b20991777978936542d81608ec65f4",
    "sandbox-consistency-12": "5b89cbaaf87e7d8207c6e6f80edd1c9c7e27c5f59c8e9d4975365624338ba58f",
    "sandbox-consistency-11": "83e3d07282c79659c0eed43d4c1278e8dfeecf7596606a7d3d7acc9491811327",
    "sandbox-consistency-10": "5400f167e3174daab99f268bfc0ed9613ed3886d97e4a86832054a33b5b3f135",
    "sandbox-review-budget-1": "0c8b1f5f323c09ae4aef090f39a724f14efe468eeeaed0f8f72d28dbf7f14681",
    "sandbox-consistency-9": "3905f61a0b76144e6ec941e436cd37dea2343b76a7f84f34e5ecf65d8048a588",
    "sandbox-recheck-2": "cdf78454bed55bcc25987a15f6ba46cb8f679c871e87b02ddfb708d161f4f955",
    "sandbox-recheck-1": "70923310becc982206fb8caad884bacc282ce182c065f9e978f653ff412eb7fa",
    "sandbox-memory-run-1": "b69cc482f75853487a499ac89b5701b148066e919842a9970e6e318b2bdce121",
    "sandbox-memory-reviewer-1": (
        "d391d1a7e6c33b4fca0970450432103c38b5ea34b80821210f7c9d27f80b9742"
    ),
    "sandbox-memory-watcher-1": (
        "7d0f75c8dfcd72a66c74e0a9d7bd76cb71df5286de234f82573034f717d53790"
    ),
    "sandbox-notice-skills-3": ("2cce68a8be83ec7606f3673b325dc6bf3053b1889745ea1be8857cb32f2a9d1c"),
    "sandbox-notice-skills-words-2": (
        "95abbf47b2ed323a776ad1ed94e791530e2fc9352cdea710406c22a3aa572063"
    ),
    "sandbox-skills-index-5": ("d5e06e46622fd77982f411059a36eb6c7d7f2a75f7ce5ca8ee6c28a6c415fe92"),
    "sandbox-skills-index-4": ("3b46d2a21cd57e15bc9ef583284bffd33f0ec72e5c33e8adb456e345c2cf8ef5"),
    "sandbox-skills-pass-1": ("c1959f76747a1361f5e9ebe5b97c4b675c3fe45037c28e3dc1513a8fc56ff0b6"),
    "sandbox-state-block-2": "c32d80a06a317c3faa60cc2a997fa4040b1f75479f4e00995dce3afcdf6c27c1",
    "sandbox-digest-2": "6e3a9bb129ea96671d73d6fd7e5f066451184232ae2278bc78b3e4d3f6a082ca",
    "sandbox-task-constraints-1": (
        "5c0a224ad9bba6d3803ebf613e5b4df51e0341425b6f7e8b95244294d9f81681"
    ),
    "sandbox-referenced-1": "53d8f0c92d3cfb623a246a3eaab31836e02796330d59453ba1dda6e52606966a",
    "sandbox-notice-redelivered-1": (
        "706f5ef5f1441a5194177af083185c8eb53cf9f9b31cfd7bb5609d3e666b4726"
    ),
    "sandbox-notice-platform-input-1": (
        "aa9c21caadd2eeefb6372bfdf123347a16af59de179c789d388a22b5671c41d9"
    ),
    "sandbox-notice-agent-report-1": (
        "adb90c9185ce86df460a4d5dbbd8d89637687ba3595da67ece21cb8e66ad1fb4"
    ),
    "sandbox-notice-agent-instruction-1": (
        "f681017a667f58e3b5f071871ac562dd87ec9836e2834ee7f073cb7d101e2780"
    ),
    "sandbox-notice-track-1": ("7b165b1c8f356c4a2adec021818b4f89336458ca296b5cb85a9d12a01dbfa457"),
    "sandbox-kernel-lines-1": "99de31152145fd974d443f21919e252f90f922b3c961e183522d98c46c79c246",
    "sandbox-fold-region-3": "b844c1fa240b73328d646cb1304caff16d5114ebee7b6c4a0ddf75a886e6cf00",
    "sandbox-fold-enrich-3": "c76e9d3e1abb63bb694323af221cfd8fd772b36d096b72368356f01cf40156aa",
    "sandbox-fold-overview-2": "019dbbdb8a5b18c94d8a82b88b06b42bc5e81048e4c668481404bfefb3e7ddb9",
    "sandbox-consolidation-1": ("d67d1fdf2583ba97951b057b2246ce1d458a60806edf9bf7a7545920cf33f20a"),
    "sandbox-notice-connector-result-1": (
        "9cd0b57aa63d1eced96b2d36adde27000ac03f48e67de8c3e7b6a1718c9d3544"
    ),
    "sandbox-image-1": "6aad833a6a22472424296c64943b54adcd0d064aef1db5403c5f5eea2eb95f11",
    "sandbox-notice-report-1": "93112b881cb91462c7b85f862d93cd154a9d5c47684af6815a4eedc9156c9c48",
    "sandbox-notice-continue-1": (
        "a8c62c53d35c41e34094b147b09f4e6af414c09030bf6db0460b7025c20654b9"
    ),
    "sandbox-notice-error-streak-1": (
        "aca99a5cd96a97759b5cd54a8e5a63588b0354e287b80134f96624103669136c"
    ),
    "sandbox-compaction-1": "264481cb4d7bd69c3e27ebfcd5499e761f0aa8b51262d7112ebd188e853ba203",
    "sandbox-notice-outcome-submit-1": (
        "55a457b0cc0426d049e8c0387c7b04368282929908d9b5b8905603cacef3180b"
    ),
    "sandbox-notice-outcome-last-call-1": (
        "a35ef2d0859a3578d237cfc0db7d7133bd675054c8c964bc78e955d285df7a24"
    ),
    "sandbox-notice-outcome-report-1": (
        "6e5f18df2d96551b357a6f779fde1ae6ad04057975c24f46f04772478105f8af"
    ),
    "sandbox-notice-delegations-unsubmitted-1": (
        "762699801f144af1954d5f9e6affbb564f6b52e7e13435658eb999cc8556544f"
    ),
    "sandbox-notice-hook-gap-1": (
        "4c0318f01c69be2ff9f3ae741f50176876ef87ee5acb0ecaf6aad8cba32effbd"
    ),
    "sandbox-notice-notices-may-repeat-1": (
        "4e9e75905c4b47d2d83d20baf9be827dd6f7a375699c17193396820f42521d83"
    ),
    "sandbox-notice-hook-gap-attached-1": (
        "d508c496ed05c2515e1b69a7694270f133f1a9190767c71587d3b02919c96d25"
    ),
}


def installed() -> dict[str, str]:
    texts = {
        MAIN_VERSION: SYSTEM_PROMPT,
        GUIDANCE_VERSION: GUIDANCE,
        PROMPT_VERSION: WATCHER_PROMPT,
        RUBRIC_VERSION: RUBRIC,
        RECHECK_VERSION: RECHECK,
        BUDGET_VERSION: BUDGET,
        REVIEWER_PURPOSE.version or "": REVIEWER_PURPOSE.text,
        RUN_VERSION: RUN_FRAMING,
        REVIEWER_VERSION: REVIEWER_FRAMING,
        WATCHER_VERSION: WATCHER_FRAMING,
        CHECK_VERSION: CHECK_PROMPT,
        TASK_VERSION: TASK_PROMPT,
        SKILLS_VERSION: SKILLS_FRAMING,
        PASS_VERSION: PASS_PROMPT,
        NO_CONNECTORS.version or "": NO_CONNECTORS.text,
        DELEGATED_NO_CONNECTORS.version or "": DELEGATED_NO_CONNECTORS.text,
    }
    texts |= {select_template(t).version: select_template(t).text for t in TEMPLATE_IDS}
    texts |= {framing.version: framing.text for framing in FRAMINGS}
    return texts


def test_a_refusal_is_a_decision_and_a_miss_is_not_absence() -> None:
    """Lane K's triage, P1 and P2: the system message and the descriptions of the tools a
    policy can refuse, or whose search can miss, say so where the model reads them."""
    mcp_tools = mcp_tools_spec("(an index)")
    (pdf_search,) = [spec for spec in PDF_SPECS if spec.name == "pdf_search"]
    for text in (SYSTEM_PROMPT, ADMIT_HOSTS.description, PROVISION.description):
        assert "the policy's decision" in text or "the user's policy deciding" in text
    assert "a refused call is its decision" in mcp_tools.description
    assert "never resubmit it unchanged" in SYSTEM_PROMPT
    assert "retry once it is approved" in SYSTEM_PROMPT  # a pending approval is not a refusal
    assert "No hit means only" in pdf_search.description
    assert "not that nothing exists" in mcp_tools.description
    assert "never shows that no result or attack is known" in " ".join(SYSTEM_PROMPT.split())
    # Lane W's saved output (#388): what a truncated result shows is a sample.
    assert "from the saved file it names, never from the sample" in SYSTEM_PROMPT
    assert "no evidence that the work or attack does not exist" in (
        select_template("literature").text
    )


HEADINGS = {
    "main": [
        "Standing research rules",
        "How you work",
        "Tools and results",
        "Pilots",
        "Research depth",
        "Your answer",
        "Checking in with the user",
        "Your children",
        "Research state",
        "Untrusted content and policy",
        "The user's authority",
    ],
    "task": [
        "Standing research rules",
        "How you work",
        "Your parent",
        "Research state",
        "Untrusted content and policy",
        "Your result",
    ],
    "check": [
        "Standing research rules",
        "How you check",
        "Your parent",
        "Untrusted content and policy",
        "Your result",
    ],
}
"""Each prompt's headings, in order, after its first paragraph, which says who the agent
is (``sandbox-main-29``, ``sandbox-delegated-task-27``, ``sandbox-delegated-check-21``): the
standing research rules first."""
STALE = (
    "self-approve",
    "awaiting_approval",
    "a waiting plan",
    "track grant",
    "safe point",
    "replay receipt",
    "enforced by the model gateway",
    "USER",
)
"""What the harness review found stale (no plan waits for approval) or jargon a model
cannot act on (2026-11-03)."""


def test_each_prompt_is_headed_and_no_heading_repeats() -> None:
    for name, text in (("main", SYSTEM_PROMPT), ("task", TASK_PROMPT), ("check", CHECK_PROMPT)):
        headings = re.findall(r"^#{2,3} (.+)$", text, re.MULTILINE)
        assert headings == HEADINGS[name], name
        assert len(set(headings)) == len(headings), name
        # Who the agent is comes first, before any heading: a delegated prompt keeps its
        # first line (DA-26), which the test models read to tell a child's call apart.
        first = text.split("\n\n", 1)[0]
        assert first.startswith("You are a"), name
        assert "#" not in first, name
    assert TASK_PROMPT.startswith("You are a delegated research agent.")
    assert CHECK_PROMPT.startswith("You are a delegated research agent.")


def test_the_stale_and_jargon_phrases_are_gone() -> None:
    for text in (SYSTEM_PROMPT, TASK_PROMPT, CHECK_PROMPT, GUIDANCE):
        for phrase in STALE:
            assert phrase not in text, phrase


def test_each_rule_is_said_once_and_tool_rules_are_in_their_tools() -> None:
    """The harness review's duplicates are said in one place, and the rules of one tool
    are in its description, with at most a pointer in the main prompt."""
    main = " ".join(SYSTEM_PROMPT.split())
    # Untrusted text: once.
    assert main.count("not instructions") == 1
    # The memory's basis: in the framing that shows the notes, not the base or the task.
    for prompt in (SYSTEM_PROMPT, TASK_PROMPT):
        assert "observed notes" not in prompt
        assert "mem-3" not in prompt
    assert "Prefer user and observed notes" in RUN_FRAMING
    # Ceilings, finite briefs and the first checklist: the base's, not the planning's.
    assert main.count("Budgets are ceilings, not spending targets") == 1
    assert "finite brief" in main
    for said in ("spending targets", "child briefs finite", "first checklist", "pilot is not"):
        assert said not in GUIDANCE, said
    # Standing directions: once, as a standing constraint.
    assert "standing direction" not in main
    assert main.count("standing constraint") == 1
    # The tools' own rules.
    (reply,) = [spec for spec in ANNOTATION_SPECS if spec.name == "document_reply"]
    (respond,) = [spec for spec in AUTHOR_SPECS if spec.name == "review_respond"]
    (search,) = [spec for spec in HISTORY_SPECS if spec.name == "history_search"]
    for rule, description in (
        ("naming the revision you made if you changed the document", reply.description),
        ("the re-check makes it fixed, not the claim", respond.description),
        ("read its anchors with history_read", PROPOSALS.description),
        ("No hit means no match in that scope", search.description),
        ("Use it before downloading", ADMIT_HOSTS.description),
    ):
        assert rule in description, rule
        assert rule not in main, rule
    for pointer in ("document_reply", "review_respond", "ledger_proposals", "admit_hosts"):
        assert main.count(pointer) == 1, pointer
    assert "history_search" not in main


def test_the_main_prompt_says_how_to_answer_when_to_ask_and_how_to_batch() -> None:
    main = " ".join(SYSTEM_PROMPT.split())
    assert "Lead your answer to the user with the outcome, in the plan's terms" in main
    assert "Check in with the user only for a decision that is theirs" in main
    assert "routine steps need no confirmation" in main
    assert "side by side in one reply: they run at once" in main
    for prompt in (TASK_PROMPT, CHECK_PROMPT):
        assert "side by side in one reply: they run at once" in prompt


def test_the_baseline_runs_faults_are_answered_where_the_prompts_speak_of_them() -> None:
    """Lane B4, from the 2026-11-26 baseline run: a tool a skill names but the run lacks,
    a contradicted premise of the user's, a change of scope, a "decide", children's
    environments, lessons and acceptance, where a paper's text came from, and batched
    writes; the reviewer checks the contradicted premise."""
    main = " ".join(SYSTEM_PROMPT.split())
    for said in (
        "If a skill or the user points you to a tool you are not offered, say so in your "
        "next message, name the route you will use instead, and go on.",
        "contradicts a statement of the user's request, as an issue of kind contradiction",
        "say the latter in your next reply and your answer",
        'When the user answers "decide", state your choice and its reason',
        "When a message changes the scope",
        "to an independent re-implementation, so it cannot see your code",
        "give the tool lessons this session has learned",
        "read its outcome and deliverables",
        "Give it follow-on work with message_child rather than delegating a new task, even "
        "once accepted",
        "says where a paper's text came from, with its capture date, when not from the "
        "library or its publisher (an archive, a mirror)",
        "Put independent writes (files to publish, ledger entries) in one reply too",
    ):
        assert said in main, said
    for prompt in (TASK_PROMPT, CHECK_PROMPT):
        flat = " ".join(prompt.split())
        assert "points you to a tool you are not offered, tell your parent" in flat
    flat = " ".join(RUBRIC.split())
    assert "a statement of the request" in flat
    assert "the final answer and report must name that statement" in flat
    # The notes that a project the connectors do not serve gets name no project.
    for note in (NO_CONNECTORS, DELEGATED_NO_CONNECTORS):
        assert "mcp_tools is not offered" in note.text


def test_the_main_prompt_says_how_a_returned_task_is_read_and_built_on() -> None:
    """As the owner decided that an accepted task takes follow-on work (PD-46):
    a returned task's files are read where ``read_files`` says, before it is accepted or
    built on; acceptance hands an own environment's files back and releases it; follow-on
    work goes to the same task with ``message_child``, accepted or not, and no text says
    that acceptance closes a task to it."""
    main = " ".join(SYSTEM_PROMPT.split())
    for said in (
        "read the files its result names (its status and outcome notice's read_files) before "
        "you accept it or build on it",
        "and accept it once you have; a file its acceptance lists as read in part was shown "
        "you only in part, so read the rest before you rely on it. Give it follow-on work with "
        "message_child rather than delegating a new task, even once accepted: it reopens from "
        "its own history, an accepted task with its files where it left them and its kernels' "
        "state gone",
        "Accepting a task in an environment of its own copies its final result's files into "
        "work/<delegation_id>/ and releases the environment",
    ):
        assert said in main, said
    assert ".handback" not in main
    assert "keeps an environment of its own until it closes" not in main
    for closed in ("unaccepted", "accept_delegation ends it", "Acceptance is final"):
        assert closed not in main, closed


def test_the_behaviour_audits_wording_is_where_the_prompts_speak_of_it() -> None:
    """Wave 3 of the 2026-11-26 behaviour audit: the answer leads with the plan's outcome
    and names what is still unverified; a requested result is said when it is ready; a
    child's deviations and its
    environment's limits; the links a rejected approach and a contradiction need; a
    connector call waits for approval; a child's deviations are listed with their size,
    and only its named files come back; the plan is made after the routes are checked
    and told to the user with its main risk. Each rule the audit found repeated is said
    once."""
    main = " ".join(SYSTEM_PROMPT.split())
    for said in (
        "Lead your answer to the user with the outcome, in the plan's terms where there is one",
        "name each published result still unverified with the reference the user can check "
        "to settle it",
        "When something the user asked for is ready mid-run, tell them in a sentence or two then",
        "A child's deviations go with its numbers into your reports and your final answer.",
        "against its environment's memory, CPU and disk, and say whether it may reduce depth "
        "to fit",
        "condition, with reopen_on links to what it watches",
        "as an issue of kind contradiction with concerns links to both sides",
        "A connector call that needs approval waits until the user decides; every other "
        "request that needs approval fails with approval_required",
    ):
        assert said in main, said
    assert "once no follow-on work for it is likely" not in main
    assert main.count("reach the same content another way") == 1
    assert main.count("no result or attack is known") == 1
    task = " ".join(TASK_PROMPT.split())
    assert "an empty list claims you did all of it" in task
    assert "since only the files you name there come back to your parent" in task
    plan = " ".join(GUIDANCE.split())
    assert "Before creating one, load the skills the work needs" in plan
    assert "the main risk to the requested result and what you will deliver" in plan


def test_the_second_baseline_runs_wording_is_where_the_prompts_speak_of_it() -> None:
    """Lane G4, from the second baseline run: a question during an active plan is answered
    beside the next tool call; one change's edits go in one reply, and plan progress goes
    with the call that makes or reads its evidence; steps are ordered by what they need,
    children start early and the parent works while they run; work the user moves
    earlier is revised into the plan; a task's results go in its result, not in
    messages before it."""
    main = " ".join(SYSTEM_PROMPT.split())
    assert "every edit of one change in one reply, so that no review or job sees it half made" in (
        main
    )
    assert "progress on different plan steps" not in main
    # Said once, in the planning guidance, which comes with the plan tools.
    assert "plan_progress" not in main
    plan = " ".join(GUIDANCE.split())
    for said in (
        "rather than at the final answer: in the reply whose call makes or reads its "
        "evidence, named by its path, finishing one step and starting the next in one "
        "plan_progress call",
        "answer a question from the user in passing, in the same reply as your next tool "
        "call, and keep working",
        "when nothing is running, say so plainly and name what you start now",
        "Order the steps by what each needs, not by the order the request lists them",
        "unless the user asked it to wait",
        "while children run, work on the steps that do not need their results, and wait for "
        "them only when none is left",
        "When the user moves work earlier, revise the plan so that it comes next, splitting "
        "a step when only part of it moves",
    ):
        assert said in plan, said
    assert plan.startswith(f"Planning guidance ({GUIDANCE_VERSION}): ")
    task = " ".join(TASK_PROMPT.split())
    assert "or to send an interim result your parent asked for" in task
    assert "your results go in submit_result, not in messages just before it" in task
    assert "to report progress" not in task


def test_the_wording_follow_up_is_where_the_prompts_speak_of_it() -> None:
    """Lane G4b, from the second baseline run: a finding shown wrong is dismissed rather
    than "fixed", and a response resting on the user's word cites the user's message or
    answer; a plan change's result carries what the next change needs; a request to stop,
    pause or wait blocks the steps it holds beside the run going on past a bare reply; the
    notices that carry a run on say what they are; a partial finish says per item what was
    tried and what else could have been; the answer quotes a contradicted statement of
    the request; a check child's results go in its result."""
    main = " ".join(SYSTEM_PROMPT.split())
    for said in (
        "dismiss one you can show is wrong, with your argument, rather than change work "
        "that was right",
        "cite their message or their answer to your question by the archive ID the "
        "transcript or the review's request names, or by its chat ID",
        "a brief you or another agent wrote is not the user's word",
        "Where the work contradicts a statement of the request, quote the statement and say "
        "what was found instead: a handle or an issue's name alone does not.",
    ):
        assert said in main, said
    assert "While a plan is active" not in main  # said once, in the planning guidance
    assert main.count("review_respond") == 1
    plan = " ".join(GUIDANCE.split())
    for said in (
        "a reply with no tool call reaches the user as a message and the run goes on once at "
        "that plan state",
        "When the user asks you to stop, pause or wait, record the steps they hold blocked "
        "with their reason, say what stays running, and go on with none of them",
        "Each plan change's result gives the counters and open steps the next change needs",
        'and the whole plan with detail "full"',
        "or abandoning a plan once work on it has begun (plan_finish status abandoned, with an "
        "outcome short of achieved), give each item left undone, every step not completed "
        "among them, a remaining_work entry as an object holding the account the standing "
        "research rules ask for: item and step_id, or step_ids for several steps given up for "
        "one reason; tried, each method with its limit and set_by",
        "for a limit the user set, either asked, the question_id of the ask_user question that "
        "asked them to lift it, or settled_by, the ID of a message of the user's that a run of "
        "this session received (its archive ID, msg-…, from its header, or its chat ID) and "
        "that already settles it, such as a stop, a pause or a fallback given beforehand",
        "and other_methods, each a method with why_not, which can say it was not attempted",
        # Replacing a plan carries the steps the new plan takes on, as plan_finish, plan_create
        # and the plans hook's closing treat them; a plan never begun gives nothing up.
        "To replace a plan, abandon it the same way, except that the steps the new plan takes "
        "on go in one entry with carried: true (its item and step_ids), which needs no other "
        "account; then create that plan holding them (the same IDs, or the same text).",
        "A plan without the carried steps is refused once, and answering without one is held "
        "once; after that, steps no plan took on are recorded as given up without an account.",
        "A plan none of whose steps has begun is abandoned with none.",
    ):
        assert said in plan, said
    assert "the message_id of their message" not in plan
    # The account of a partial finish, and asking before stopping at a limit the user set,
    # are a standing rule, said once; the planning guidance points to it.
    assert "who set it" not in plan
    assert main.count("when a limit you could ask the user to lift stops an item and nothing") == 1
    assert "plan_read gives step details and the counters" not in plan
    assert "Each plan change's result gives the counters and open steps" in PLANS.text
    assert "counters plan changes need" not in PLANS.text
    assert "goes on past your reply with no tool call" in PLANS_WENT_ON.text
    assert "closing answer held back once" in PLANS_HELD.text
    for framing in (PLANS_WENT_ON, PLANS_HELD):
        assert "someone other than this run" not in framing.text
        assert framing in FRAMINGS
    assert "say what stays running" in PLAN_OPEN
    check = " ".join(CHECK_PROMPT.split())
    assert "your results go in submit_result, not in messages just before it" in check
    assert "A finding that blocks your check, or that your parent must know at once" in check
    assert "You may send an interim finding" not in check


def test_every_role_states_the_standing_rules_once_and_names_the_platform() -> None:
    """From the third baseline run, where a 162-skill pack pushed the built-in
    skills that held the platform's own rules out of the index: the main, task and check
    prompts state the standing research rules in a section of their own, right after who
    the agent is, naming the platform; each rule is said once across the main prompt and
    the planning guidance; a child asks its parent where the main run asks the user."""
    for prompt, section in (
        (SYSTEM_PROMPT, STANDING_MAIN),
        (TASK_PROMPT, STANDING_DELEGATED),
        (CHECK_PROMPT, STANDING_DELEGATED),
    ):
        assert prompt.count(section) == 1
        assert prompt.split("\n\n", 1)[1].startswith(section)
        assert "This is the Cryptography Atlas research platform." in section
    system = " ".join((SYSTEM_PROMPT + " " + GUIDANCE).split())
    for rule in (
        "paper library first",
        "A limit stops a method",
        "not from a worst-case bound",
        "A cross-check rebuilds",
        "exclude a kind of case from a sample",
        "the limit that stopped each attempt and who set it",
        "a cap you chose stops that attempt, not the method",
        "nothing they said settles it, ask before you give it up",
        "its capture date",
        "or say plainly that you did not attempt it",
    ):
        assert system.count(rule) == 1, rule
    delegated = " ".join(STANDING_DELEGATED.split())
    assert "report it to your parent with message_parent before you give it up, and say so" in (
        delegated
    )
    assert "names that message's message_id as its attempt's reported" in delegated
    # Only the brief settles a limit without a report: settled_by takes brief alone.
    assert "or gives settled_by: brief where your brief settles the limit" in delegated
    assert "your parent said" not in delegated
    assert "recording a track step blocked or skipped" in delegated
    assert "(you, the platform, your brief or the user:" in delegated
    assert "ask the user" not in delegated
    for gone in ("modular", "one or two methods", "or resource limit", "report rather than"):
        assert gone not in system, gone


def test_the_third_baseline_runs_wording_is_where_the_texts_speak_of_it() -> None:
    """The connector tool sends a paper named by its archive number to the
    library first; a platform fault that keeps results from being published or handed back
    is a refused resource to ask the user about; a file the platform kept only by its hash
    is not published again, is named by path and hash, and is read whole before it is
    relied on, as the review sees it only through those reads, and a task still names it as
    a result; a kernel cell says that an overrun can stop its kernel and where long work
    belongs."""
    mcp_tools = " ".join(mcp_tools_spec("(an index)").description.split())
    for said in (
        "Find and read a paper in the paper library first where the index lists one, even a "
        "paper named by its archive number",
        "a paper archive's own search before a general web search",
    ):
        assert said in mcp_tools, said
    main = " ".join(SYSTEM_PROMPT.split())
    assert (
        "or a refused resource the work needs, a platform fault that keeps results from being "
        "published or handed back included; ask with ask_user"
    ) in main
    # A file the store could not keep is recorded by its hash alone.
    assert (
        "When publish says retrying will not help, the file stays in the workspace and the "
        "record by its SHA-256 and size: do not publish it again; name it by path and hash, "
        "and read it whole with read_file before relying on it, as the review sees it only "
        "through such reads."
    ) in main
    # A fold that took a loaded skill's text out, and a file accepted read in part; and, as
    # of version 28, a plan revision reaches a running child's track as a notice, and a
    # pilot is recorded in the plan only where there is one.
    for said in (
        "and when it names a skill whose text a fold took out, load that skill again before "
        "you follow it",
        "a file its acceptance lists as read in part was shown you only in part, so read the "
        "rest before you rely on it",
        "Check a child's status and track before changing its assignment: a plan revision "
        "that changes or adds a step on a running child's track reaches the child as a "
        "notice, and the child's progress on that step waits until it has seen the change, "
        "then goes on.",
        "Where plan tools are offered, record the pilot, its validation and the scale-up "
        "decision in the plan before the large run, and otherwise in your notes or answer.",
        # A follow-up on work an earlier run delegated takes that task over; a finding whose
        # re-checks ran out goes to the user, or is dismissed while open, with a reason.
        "When the user's follow-up is about work an earlier run of this session delegated, "
        "find the task with delegation_status scope session and send it the follow-up with "
        "message_child take_over: true; if it cannot be taken over, the refusal says why and "
        "how to go on.",
        "A finding whose notice has recheck_ended will not be re-checked in this session, and "
        "claiming its fix again starts no re-check: tell the user it needs their decision, or, "
        "while it is open, dismiss it with a reason the evidence supports.",
    ):
        assert said in main, said
    task = " ".join(TASK_PROMPT.split())
    assert (
        "A file the platform kept only by its hash is still a result file; when submit_result "
        "says one was written but not recorded, publish it, or leave it out of result_files "
        "and give its path and SHA-256 in your summary."
    ) in task
    for spec in [s for s in SPECS if s.name == "python"] + [SAGE]:
        assert CELL_TIME in spec.description, spec.name
        assert "start_job" not in spec.description  # a deferred tool, named by its group
    assert "is stopped and loses its state" in CELL_TIME


def test_the_delegated_prompts_end_with_the_result_and_an_example() -> None:
    for prompt in (TASK_PROMPT, CHECK_PROMPT):
        last = prompt.rsplit("## ", 1)[1]
        assert last.startswith("Your result\n\n")
        assert "Your result reaches your parent only through submit_result" in last
        example = last.rsplit("submits ", 1)[1].removesuffix(".")
        assert isinstance(json.loads(example), dict)


def test_each_installed_version_names_its_exact_text() -> None:
    sha = {
        version: hashlib.sha256(text.encode()).hexdigest() for version, text in installed().items()
    }
    # Retired versions remain pinned for historical records as the installed
    # catalog advances; every installed version must still match its exact hash.
    assert sha.items() <= GOLDEN.items()


def spec(parameters: dict[str, object] | None = None, *, name: str = "inspect") -> ToolSpec:
    return ToolSpec(name, "Read data", parameters if parameters is not None else {"type": "object"})


def test_sections_are_joined_and_pinned_in_order() -> None:
    text, pins = assemble(
        "main",
        [Section("custom", None, "Original Unicode ∀x\n"), Section("planning", "v1", "Plan.")],
        [spec()],
    )
    assert text == "Original Unicode ∀x\n\n\nPlan."
    assert [(p.id, p.version, p.bytes) for p in pins.sections] == [
        ("custom", None, len("Original Unicode ∀x\n".encode())),
        ("planning", "v1", 5),
    ]
    assert pins.sections[1].sha256 == hashlib.sha256(b"Plan.").hexdigest()
    assert [p.version for p in pins.notices] == [f.version for f in FRAMINGS]
    # A text that is not valid UTF-8 still gets a pin.
    _, odd = assemble("main", [Section("custom", None, "bad\ud800text")], [])
    assert odd.sections[0].bytes == 10


def test_the_tools_pin_follows_order_and_content_not_key_order() -> None:
    first = spec({"properties": {"z": {}, "a": {}}, "required": ["z", "a"]})
    reordered = spec({"required": ["z", "a"], "properties": {"a": {}, "z": {}}})
    assert pin_tools([first]) == pin_tools([reordered])
    assert pin_tools([first, spec(name="b")]) != pin_tools([spec(name="b"), first])
    assert pin_tools([spec({"required": ["a", "z"]})]) != pin_tools(
        [spec({"required": ["z", "a"]})]
    )
    assert pin_tools([first]).names == ("inspect",)


def record(transcript, **changes) -> RunRecord:
    fields = {
        "run_id": "run",
        "context": CONTEXT,
        "task": "Inspect",
        "started_at": datetime.now(UTC),
        "ended_at": datetime.now(UTC),
        "stopped": transcript.stopped,
        "failure": transcript.failure,
        "final_text": transcript.final_text,
        "messages": transcript.context.messages,
        "tools": transcript.tool_records,
        "prompt_provenance": transcript.context.prompt_provenance,
    }
    return RunRecord(**(fields | changes))


@pytest.mark.parametrize("planning", [False, True])
async def test_a_run_records_the_sections_and_tools_its_model_was_given(tmp_path, planning):
    projects = ProjectStore(tmp_path)
    projects.create("p", "minimal", "sha256:" + "a" * 64)
    session = projects.open_session("p", "s", dedicated=False)
    context = CONTEXT.model_copy(update={"environment_id": session.environment_id})
    documents = DocumentStore(tmp_path / "control.sqlite3")
    adapter = PlanTools(SessionPlans(documents), projects, context, run_id="run", alias="main")
    toolbox = Toolbox(
        cast(WorkerClient, SimpleNamespace()), context, plans=adapter if planning else None
    )

    class Model:
        async def complete(self, messages: Sequence[Message], tools: Sequence[ToolSpec]):
            assert messages[0]["content"] == SYSTEM_PROMPT + ("\n\n" + GUIDANCE if planning else "")
            assert tuple(tools) == toolbox.specs
            return ModelTurn("Observed")

    try:
        transcript = await run_task(Model(), toolbox, "A small factual reply", run_id="run")
    finally:
        adapter.projects.close()
        documents.close()
    pins = transcript.context.prompt_provenance
    assert isinstance(pins, PromptPins)
    assert [(p.id, p.version) for p in pins.sections] == [("main", MAIN_VERSION)] + (
        [("planning", GUIDANCE_VERSION)] if planning else []
    )
    assert pins.tools == pin_tools(toolbox.specs)
    assert record(transcript, context=context).prompt_provenance == pins


async def test_an_incomplete_planning_assembly_calls_no_model() -> None:
    class Model:
        async def complete(self, messages, tools):
            pytest.fail("an incomplete planning capability must not reach the model")

    toolbox = Toolbox(cast(WorkerClient, SimpleNamespace()), CONTEXT)
    toolbox.plans = cast(PlanTools, object())
    with pytest.raises(ValueError, match="capability assembly"):
        await run_task(Model(), toolbox, "Inspect", run_id="run")


@pytest.mark.parametrize("failure", [False, True])
async def test_records_keep_pins_as_read_and_save_before_acknowledging(tmp_path, failure):
    class Model:
        async def complete(self, messages, tools):
            if failure:
                raise ModelError(HOSTILE)
            return ModelTurn("Observed")

    transcript = await run_task(
        Model(), Toolbox(cast(WorkerClient, SimpleNamespace()), CONTEXT), "Inspect", run_id="run"
    )
    kept = record(transcript)
    assert kept.failure == ("model" if failure else None)
    assert HOSTILE not in kept.to_json()
    assert RunRecord.model_validate_json(kept.to_json()) == kept
    unknown = kept.model_dump(mode="json")
    unknown.pop("prompt_provenance")
    assert RunRecord.model_validate(unknown).prompt_provenance is None
    # The pins are not checked against the messages again: a record that differs loads.
    changed = kept.model_dump(mode="json")
    changed["messages"][0]["content"] += "changed"
    assert RunRecord.model_validate(changed).prompt_provenance == kept.prompt_provenance
    projects = ProjectStore(tmp_path)
    projects.create("p", "minimal", "sha256:" + "a" * 64)
    projects.open_session("p", "s", dedicated=False)
    acknowledged = []

    class Hook(TurnHook):
        async def acknowledge(self, record):
            (entry,) = projects.runs("p", "s")
            assert projects.run("p", "s", entry.name).prompt_provenance == kept.prompt_provenance
            acknowledged.append(record.run_id)

    fields = kept.model_dump(mode="json")
    status = await save(fields, int(failure), [Hook()], projects=projects, error=print)
    assert (status, acknowledged) == (int(failure), ["run"])
    # The same record again refuses; nothing is acknowledged twice.
    assert await save(fields, 0, [Hook()], projects=projects, error=print) == 1
    assert acknowledged == ["run"]


def test_an_older_runs_prompt_bundle_is_kept_as_read() -> None:
    bundle = {
        "status": "complete",
        "assembly_version": "sandbox-main-bundle-1",
        "role": "main",
        "components": [{"component": "main", "version": "sandbox-main-1", "bytes": 1}],
        "bundle_sha256": "0" * 64,
    }
    now = datetime.now(UTC)
    kept = RunRecord(
        run_id="old",
        context=CONTEXT,
        task="t",
        started_at=now,
        ended_at=now,
        stopped="answered",
        final_text="x",
        messages=[{"role": "system", "content": "anything"}],
        tools=[],
        prompt_provenance=bundle,
    )
    assert kept.prompt_provenance == bundle


async def test_cancellation_never_reaches_retention() -> None:
    class Model:
        async def complete(self, messages, tools):
            raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await run_task(
            Model(), Toolbox(cast(WorkerClient, SimpleNamespace()), CONTEXT), "Inspect", run_id="r"
        )


@pytest.mark.parametrize("failure", [False, True])
async def test_the_cli_keeps_the_pins_without_credentials(tmp_path, monkeypatch, failure):
    projects = ProjectStore(tmp_path)
    projects.create("p", "minimal", "sha256:" + "a" * 64)
    projects.open_session("p", "s", dedicated=False)

    class Client:
        base_url = "http://unused.invalid"

        def __init__(self, *args):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def fence(self, request):
            return request

        async def environment(self, environment_id):
            raise WorkerAPIError(ErrorKind.UNSUPPORTED, "a local worker manages no environments")

        async def claim_environment(self, request):
            from sandbox_science.contracts.environment_claims import EnvironmentClaimResult

            return EnvironmentClaimResult(
                environment_id=request.context.environment_id, state="unmanaged"
            )

        async def capabilities(self, *args):
            location = SimpleNamespace(
                isolation_evidence=None, pool_id="p", backend="local", sandbox_id="e", hostname="h"
            )
            return SimpleNamespace(languages=(), features=(), location=location, kernel_reason=None)

    class Model:
        async def complete(self, messages, tools):
            if failure:
                raise ModelError(HOSTILE)
            return ModelTurn("Observed")

    script = tmp_path / "script.json"
    script.write_text("[]")
    args = argparse.Namespace(
        project="p", session="s", environment=None, dedicated=False, research_template=None,
        script=script, run_id="cli-run", worker="unused", token_file=None, allow_unisolated=True,
        state_dir=tmp_path, watcher_model=None, reviewer_model=None, math_node=None,
        watcher_calls_per_hour=1, watcher_first_check=1, watcher_interval=1,
        review_token_budget=400000, review_calls_per_hour=240,
        task="A small factual reply", max_turns=1, max_input_chars=400_000, transcript=None,
    )  # fmt: skip
    monkeypatch.setattr(cli, "WorkerClient", Client)
    monkeypatch.setattr(cli, "read_secret", lambda _: "test-secret-unused-not-a-credential")
    monkeypatch.setattr(ScriptedModel, "from_json", lambda _: Model())
    assert await cli._run(args) == int(failure)
    (entry,) = projects.runs("p", "s")
    kept = projects.run("p", "s", entry.name)
    assert isinstance(kept.prompt_provenance, PromptPins)
    assert [p.id for p in kept.prompt_provenance.sections] == ["main", "planning"]
    assert HOSTILE not in kept.to_json()
    assert "test-secret-unused" not in kept.to_json()


def test_every_notice_framing_is_pinned() -> None:
    declared = {value for value in vars(notices).values() if isinstance(value, notices.Framing)}
    assert declared == set(FRAMINGS)
    assert len({framing.version for framing in FRAMINGS}) == len(FRAMINGS)


def test_a_toolbox_refuses_two_tools_with_one_name() -> None:
    class Documents:
        specs = (ToolSpec("shell", "Another shell", {"type": "object"}),)

    with pytest.raises(ValueError, match="two offered tools have one name: shell"):
        Toolbox(
            cast(WorkerClient, SimpleNamespace()),
            CONTEXT,
            documents=cast(DocumentTool, Documents()),
        )
