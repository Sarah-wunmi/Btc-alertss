name: btc-alerts
on:
  schedule:
    - cron: "0 6 * * *"   # 07:00 Lagos; the program waits until 08:00
  workflow_dispatch:
    inputs:
      mode:
        description: "test, run or report"
        default: "test"
permissions:
  contents: write
jobs:
  watch:
    runs-on: ubuntu-latest
    timeout-minutes: 355
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-python@v5
        with:
          python-version: "3.12"
      - run: pip install pandas numpy
      - run: python -u bot.py ${{ github.event.inputs.mode }}
        env:
          DISCORD_WEBHOOK_URL: ${{ secrets.DISCORD_WEBHOOK_URL }}
      - name: Save the journal
        if: always()
        run: |
          if [ -f trades.csv ]; then
            git config user.name "journal-bot"
            git config user.email "journal-bot@users.noreply.github.com"
            git add trades.csv
            git diff --cached --quiet || (git commit -m "Update journal" && git pull --rebase && git push)
          fi
      - uses: actions/upload-artifact@v4
        if: always()
        with:
          name: trades
          path: trades.csv
          if-no-files-found: ignore
