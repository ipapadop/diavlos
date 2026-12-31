<!-- SPDX-License-Identifier: Apache-2.0 -->

Each call of your shell tool makes you read your whole context again, so use few calls and short output:

- Put all steps that do not need a decision from you in one call.
- Write long output to a file, and print only the lines that you need.
- End the session in the same call as the last command.
