import unittest
from decimal import Decimal

from types import SimpleNamespace

from bridge.ask import AskConversation, AskResult
from bridge.sums import calculate, hint, problem, read_table, settle

USAGE = "\n".join(
    "\t".join(row)
    for row in (
        ("Service", "Usage", "Unit", "Cost", "Cur"),
        ("EC2", "100", "Hrs", "1,204.50", "USD"),
        ("EC2", "100", "Hrs", "1,204.50", "USD"),
        ("EC2", "50", "Hrs", "1.600.000", "IDR"),
        ("EC2", "50", "Hrs", "160.000", "IDR"),
        ("S3", "0.500", "TB", "12.50", "USD"),
        ("S3 Glacier", "200", "GB", "3.25", "USD"),
    )
)


class SumsTest(unittest.TestCase):
    def test_plain_arithmetic_is_exact(self):
        self.assertEqual(settle("Total: [[4*4+6*8]] vCPUs"), "Total: 64 vCPUs")
        self.assertEqual(
            settle("[[29.76+118.56+71.04+66.24+154.80+302.94+153.12+137.76+326.70+217.80+176.16]] USD"),
            "1,754.88 USD",
        )
        self.assertEqual(settle("[[0.1+0.2]]"), "0.3")
        self.assertEqual(settle("[[1,204,000/2]]"), "602,000")

    def test_table_totals_skip_duplicates_and_keep_currencies_apart(self):
        answer = "[[sum(Cost; Service=EC2; Cur=USD; distinct) + sum(Cost; Service=EC2; Cur=IDR; distinct)/16000]]"
        self.assertEqual(settle(answer, USAGE), "1,314.50")
        self.assertEqual(settle("[[count(Service~S3)]] of [[count()]]", USAGE), "2 of 6")
        self.assertEqual(settle("[[sum(usage; unit=TB)*1000 + sum(usage; unit=GB; service~s3)]] GB", USAGE), "700 GB")
        self.assertEqual(settle("[[max(Cost; Cur=USD)]]", USAGE), "1,204.50")
        self.assertEqual(settle("[[count(“Usage” > 60)]]", USAGE), "3")

    def test_a_row_value_can_be_a_product(self):
        boq = read_table("Item\tQty\tUnit price\nECS\t12\t86.14\nEVS\t12\t30\nEIP\t1\t1,270.5\nNote\t-\t-")
        self.assertEqual(calculate("sum(Qty*Unit price)", boq), Decimal("2664.18"))
        self.assertEqual(calculate("sum(Qty * Unit price * 12; Item=ECS; Item=EVS)", boq), Decimal("16724.16"))

    def test_the_model_hears_what_went_wrong(self):
        self.assertEqual(problem("[[sum(Cost; Cur=USD)]] and [[5/0]]", USAGE), "")
        told = problem("[[sum(vCPUs*Cost)]]", USAGE)
        self.assertIn("[[sum(vCPUs*Cost)]]: no column vCPUs", told)

    def test_the_plan_stays_hidden(self):
        self.assertEqual(settle("<work>4*4 is 16</work>\n\nIt is [[4*4]]."), "It is 16.")
        self.assertEqual(settle("<work>never closed"), "never closed")
        self.assertEqual(settle("No plan here."), "No plan here.")

    def test_text_for_a_cell_has_no_separators(self):
        self.assertEqual(settle("App\t[[6*8*730]]", plain=True), "App\t35040")

    def test_a_calculation_that_fails_never_shows_a_made_up_number(self):
        self.assertEqual(settle("[[sum(Price; Service=EC2)]]", USAGE), "(couldn't calculate)")
        self.assertEqual(settle("[[sum(Cost)]]"), "(couldn't calculate)")
        self.assertEqual(settle("[[5/0]]"), "5/0")
        self.assertEqual(settle("See [[the wiki page]]"), "See the wiki page")

    def test_only_arithmetic_runs(self):
        for text in ("__import__('os').getcwd()", "2**99999", "(1).__class__", "'a'*9", "True+1"):
            with self.subTest(text=text), self.assertRaises((ValueError, SyntaxError)):
                calculate(text)

    def test_amounts_follow_the_notation_of_their_column(self):
        euro = "a;b\nx;1.204,50\ny;12,5\nz;3.000\n"
        self.assertEqual(calculate("sum(b)", read_table(euro)), Decimal("4217.0"))
        self.assertEqual(calculate("sum(b)", read_table("a\tb\nx\t(5)\ny\t$12\nz\t12,500")), Decimal("12507"))

    def test_one_dot_groups_thousands_only_when_the_column_says_so(self):
        table = read_table("Svc\tCost\tCur\nS3\t210.400\tIDR\nEC2\t1.136.640\tIDR\nS3\t16.15\tUSD\nEC2\t1,204.50\tUSD")
        self.assertEqual(calculate("sum(Cost; Svc=S3; Cur=IDR)", table), Decimal(210400))
        self.assertEqual(calculate("sum(Cost; Svc=S3; Cur=USD)", table), Decimal("16.15"))
        sizes = read_table("Bucket\tTB\na\t1.234\nb\t12.500\nc\t3\nd\t0.5")
        self.assertEqual(calculate("sum(TB)", sizes), Decimal("17.234"))

    def test_amounts_that_read_two_ways_are_not_guessed(self):
        costs = read_table("Item\tCost\na\t210.400\nb\t160.000\nc\t12.500\nd\t3")
        self.assertEqual(settle("[[sum(Cost)]]", costs and "Item\tCost\na\t210.400\nb\t160.000\nc\t12.500\nd\t3"), "(couldn't calculate)")
        self.assertIn("210.400 can mean 210400 or a decimal", problem("[[sum(Cost)]]", "Item\tCost\na\t210.400\nb\t160.000\nc\t12.500\nd\t3"))

    def test_by_gives_each_group_its_own_total_with_the_largest_first(self):
        answer = "[[sum(Cost; Cur=USD; distinct; by Service)+sum(Cost; Cur=IDR; distinct; by Service)/16000]]"
        self.assertEqual(settle(answer, USAGE), "EC2: 1,314.50; S3: 12.50; S3 Glacier: 3.25")
        self.assertEqual(settle("[[count(by Unit)]]", USAGE), "Hrs: 4; TB: 1; GB: 1")
        self.assertEqual(settle("[[sum(Cost; by Service; by Cur)]]", USAGE), "(couldn't calculate)")
        many = "Id\tCost\n" + "\n".join(f"r{n}\t{n}" for n in range(80))
        self.assertEqual(settle("[[sum(Cost; by Id)]]", many), "(couldn't calculate)")

    def test_amounts_copied_out_of_a_long_table_ask_for_a_table_sum(self):
        long = USAGE + "".join(f"\nRDS\t{n}\tHrs\t{n}.25\tUSD" for n in range(100, 120))
        copied = "[[1204.50+12.50+3.25+100.25+101.25]]"
        self.assertIn("by hand", problem(copied, long))
        self.assertIn("by hand", problem("It is USD (1204.50+12.50+3.25)+(100.25+101.25)/1.", long))
        self.assertEqual(problem("Cost\n1204.50\t12.50\t3.25\t100.25\t101.25", long), "")
        self.assertEqual(problem(copied, USAGE), "")
        self.assertEqual(problem("[[4*4+6*8+16000/2]]", long), "")
        self.assertEqual(problem("[[sum(Cost; Cur=USD)]]", long), "")

    def test_a_value_the_column_never_has_asks_again_with_the_real_ones(self):
        note = problem("[[sum(Cost; Service=AmazonEC2)]]", USAGE)
        self.assertIn("no Service is AmazonEC2; it has ec2, s3, s3 glacier", note)
        self.assertEqual(settle("[[count(Cost>9000000)]]", USAGE), "0")

    def test_indonesian_amounts_with_comma_decimals(self):
        rupiah = "Item;Cost\nA;210.400\nB;12,50\nC;5,00\nD;1.000"
        self.assertEqual(settle("[[sum(Cost)]]", rupiah), "211,417.50")
        self.assertEqual(settle("[[sum(Cost; Cost>100000)]]", rupiah), "210,400")

    def test_a_comparison_reads_numbers_the_way_its_column_does(self):
        costs = "Item;Cost\nA;1.204.500\nB;210.400\nC;100.500\nD;7"
        self.assertEqual(settle("[[sum(Cost; Cost>100000)]]", costs), "1,515,400")
        self.assertEqual(settle("[[sum(Cost; Item=B; Cost>100)]]", costs), "(couldn't calculate)", "one row says nothing")
        sizes = "Bucket\tTB\na\t1.234\nb\t12.500\nc\t3\nd\t0.5"
        self.assertEqual(settle("[[sum(TB; TB>1)]]", sizes), "16.73")

    def test_another_currency_s_decimal_comma_never_changes_these_cents(self):
        mixed = "Service;Cost;Cur\nEC2;16.15;USD\nS3;12,50;IDR\nRDS;5,00;IDR\nEBS;2.10;USD"
        self.assertEqual(settle("[[sum(Cost; Cur=USD)]]", mixed), "18.25")

    def test_a_decimal_comma_with_three_places_still_shows_dot_thousands(self):
        rupiah = "Item;Cost\nA;210.400\nB;0,125\nC;1.000\nD;7"
        self.assertEqual(settle("[[sum(Cost)]]", rupiah), "211,407.13", "rounded half up, as a spreadsheet does")

    def test_a_comma_and_a_dot_that_each_read_two_ways_are_not_guessed(self):
        both = "Item;Cost\nA;1,125\nB;210.400\nC;7\nD;8"
        self.assertEqual(settle("[[sum(Cost)]]", both), "(couldn't calculate)")

    def test_a_limit_written_with_dot_thousands_is_read_that_way(self):
        costs = "Item;Cost\nA;1.204.500\nB;50.000\nC;100.500\nD;7"
        self.assertEqual(settle("[[sum(Cost; Cost>100.000)]]", costs), "1,305,000")
        self.assertEqual(settle("[[sum(Cost; Cost>100.5)]]", costs), "1,355,000")

    def test_a_note_under_a_short_table_is_skipped(self):
        prices = "Item,Price\np1,50\np2,60\np3,70\nNote: list prices"
        self.assertEqual(settle("[[sum(Price)]]", prices), "180")

    def test_work_tags_in_my_own_text_stay(self):
        self.assertEqual(settle("<work>DRAFT</work>", "<work>draft</work>"), "<work>DRAFT</work>")
        self.assertEqual(settle("<work>plan</work><work>DRAFT</work>", "<work>draft</work>"), "<work>DRAFT</work>")

    def test_signs_and_percentages_written_around_the_amount(self):
        costs = "Service;Cost\nA;-$1,204.50\nB;-$100.00\nC;$(50.00)\nD;$10.00"
        self.assertEqual(settle("[[sum(Cost)]]", costs), "-1,344.50")
        self.assertEqual(settle("[[sum(Cost; Cost<0)]]", costs), "-1,354.50")
        rates = "Item;Rate;Cost\nA;10%;100\nB;5%;200\nC;1%;50\nD;0%;0"
        self.assertEqual(settle("[[sum(Rate*Cost)]]", rates), "20.50")

    def test_another_currency_s_comma_never_makes_these_dots_thousands(self):
        mixed = "Service;Cost;Cur\nEC2;1.125;USD\nS3;2.125;USD\nRDS;12,50;IDR\nEBS;5,00;IDR"
        self.assertEqual(settle("[[sum(Cost; Cur=USD)]]", mixed), "(couldn't calculate)")
        self.assertEqual(settle("[[sum(Cost; Cur=IDR)]]", mixed), "17.50")

    def test_rows_that_match_every_filter_decide_how_amounts_read(self):
        mixed = "Service;Cost;Cur;Env\nEC2;1.125;USD;prod\nS3;2.125;USD;dev\nRDS;12,50;IDR;prod\nEBS;5,00;IDR;dev"
        self.assertEqual(settle("[[sum(Cost; Cur=USD; Env=prod)]]", mixed), "(couldn't calculate)")

    def test_text_in_brackets_and_a_minus_at_the_end(self):
        self.assertEqual(settle("[[sum(Cost)]]", "Service;Cost\nA;50 (2 units)\nB;60\nC;70\nD;10"), "190")
        self.assertEqual(settle("[[sum(Cost)]]", "Service;Cost\nA;1,204.50-\nB;100.00\nC;50.00\nD;10.00"), "-1,044.50")
        self.assertEqual(settle("[[sum(Cost)]]", "Item;Cost;Period\nA;10;2024-01\nB;20;2024-02\nC;30;2024-03\nD;40;2024-04"), "100")

    def test_an_unknown_value_to_leave_out_is_retried(self):
        table = "Service;Cost\nEC2;100\nS3;50\nRDS;20\nEBS;10"
        self.assertEqual(settle("[[sum(Cost; Service!=AmazonEC2)]]", table), "(couldn't calculate)")
        self.assertEqual(settle("[[sum(Cost; Service!=EC2)]]", table), "80")

    def test_plain_text_keeps_commas_in_names(self):
        table = "Service;Cost\nEC2, Linux;1000\nS3;20\nRDS;30\nEBS;40"
        self.assertIn("EC2, Linux: 1000", settle("[[sum(Cost; by Service)]]", table, plain=True))

    def test_copied_text_marks_around_amounts(self):
        self.assertEqual(settle("[[sum(Cost)]]", "Service;Cost\nA;100 (5% tax)\nB;60\nC;70\nD;10"), "240")
        self.assertEqual(settle("[[sum(Cost)]]", "Service;Cost\nA;\u22121,204.50\nB;100.00\nC;50.00\nD;10.00"), "-1,044.50")
        self.assertEqual(settle("[[count()]]", "Service | Cost\n---|---\nEC2 | 50\nS3 | 60\nRDS | 70"), "3")

    def test_rows_outside_the_currency_never_decide(self):
        sizes = "Bucket\tEnv\tTB\na\tprod\t1.234\nb\tprod\t12.500\nc\tdev\t0.5\nd\tdev\t3"
        self.assertEqual(settle("[[sum(TB; Env=prod)]]", sizes), "(couldn't calculate)")
        mixed = "Service;Cost;Cur;Env\nEC2;1.125;USD;prod\nS3;2.125;USD;dev\nRDS;1.204,50;IDR;prod\nEBS;5.000,00;IDR;dev"
        self.assertEqual(settle("[[sum(Cost; Cur=USD; Env=prod)]]", mixed), "(couldn't calculate)")

    def test_a_total_row_stays_in_the_table_and_a_filter_leaves_it_out(self):
        prices = "Item,Price\np1,50\np2,60\np3,70\nTotal,180\nTotal Storage,40"
        self.assertEqual(settle("[[sum(Price)]] from [[count()]]", prices), "400 from 5", "no row is dropped by guessing")
        self.assertEqual(settle("[[sum(Price; Item!=Total)]] from [[count(Item!=Total)]]", prices), "220 from 4")
        self.assertIn("Item!=Total", hint(prices))

    def test_a_comparison_reads_amounts_like_the_rows_its_filters_pick(self):
        mixed = "Service;Cost;Cur;Env\nEC2;1.125;USD;prod\nEC2;16.15;USD;dev\nRDS;5.000,00;IDR;prod\nEBS;7;IDR;dev"
        self.assertEqual(settle("[[sum(Cost; Cur=USD; Env=prod; Cost>10)]]", mixed), "0")

    def test_letter_case_and_names_in_plain_text(self):
        self.assertEqual(settle("<WORK>plan</WORK>Result [[2*3]]"), "Result 6")
        plans = "Plan;Cost\nPlan 1,000;5000\nPlan 2,000;60\nPlan 3,000;70"
        self.assertEqual(settle("[[sum(Cost; by Plan)]]", plans, plain=True), "Plan 1,000: 5000; Plan 3,000: 70; Plan 2,000: 60")

    def test_filters_in_any_order_read_only_the_rows_they_keep(self):
        mixed = "Service;Cost;Cur\nEC2;16.15;USD\nS3;2.10;USD\nRDS;5.000,00;IDR\nEKS;7;IDR"
        self.assertEqual(settle("[[sum(Cost; Cost>100; Cur=USD)]]", mixed), "0")
        usd = "Service;Cost;Cur\nEC2;1.125;USD\nS3;2.125;USD\nRDS;5.000,00;IDR\nEKS;7;IDR"
        self.assertEqual(settle("[[sum(Cost; Cur!=IDR)]]", usd), "(couldn't calculate)")

    def test_groups_the_filters_leave_empty_are_left_out(self):
        table = "Service;Cost;Cur\nEC2;100;USD\nS3;50;USD\nRDS;30;IDR\nEBS;20;IDR\nTotal;200;USD"
        self.assertEqual(settle("[[sum(Cost; Cur=USD; Service!=Total; by Service)]]", table), "EC2: 100; S3: 50")

    def test_an_amount_written_as_text_is_not_skipped(self):
        self.assertEqual(settle("[[sum(Cost)]]", "Item;Cost\nEC2;100\nS3;TBD\nRDS;50\nEBS;25"), "(couldn't calculate)")
        self.assertIn("S3 has TBD", problem("[[sum(Cost)]]", "Item;Cost\nEC2;100\nS3;TBD\nRDS;50\nEBS;25"))
        self.assertEqual(settle("[[sum(Hours)]]", "Item;Hours\nWeb;730\nS3;-\nApp;730\nDB;n/a"), "1,460")

    def test_a_plan_before_text_that_holds_work_tags_is_still_left_out(self):
        self.assertEqual(settle("<work>plan</work>Result", "see <work>draft</work>", plain=True), "Result")

    def test_a_reply_that_is_only_a_plan_never_goes_into_the_document(self):
        with self.assertRaises(ValueError):
            settle("<work>hidden plan 2*3</work>", "draft", plain=True)
        self.assertEqual(settle("[[0.00001225]]"), "0.0000123")

    def test_only_the_plan_at_the_start_is_left_out(self):
        self.assertEqual(settle("<work>plan</work>Keep <root><work>draft</work></root>"), "Keep <root><work>draft</work></root>")

    def test_no_row_of_a_table_is_left_out(self):
        prices = "Item,Price\n" + "\n".join(f"p{n},50" for n in range(9)) + "\np9,100,\nNote: list prices"
        self.assertEqual(settle("[[sum(Price)]] from [[count()]]", prices), "550 from 10")
        self.assertIsNone(read_table("a,b\n1,2\n3,4\n5,6,7\n8,9"))
        self.assertIsNone(read_table("a,b\n" + "x" * 140000 + ",1\n1,2\n3,4"))

    def test_small_results_and_literal_brackets_survive(self):
        self.assertEqual(settle("[[1/25000]]"), "0.00004")
        self.assertEqual(settle("Use `if [[ -f flag ]]; then` here"), "Use `if [[ -f flag ]]; then` here")
        self.assertEqual(settle("```bash\n[[ $a == 1 ]]\n```"), "```bash\n[[ $a == 1 ]]\n```")
        self.assertEqual(settle("Keep [[Total]] as is", "Header [[Total]]"), "Keep [[Total]] as is")

    def test_a_replacement_that_cant_be_worked_out_never_reaches_the_document(self):
        conversation = AskConversation.start(SimpleNamespace(text="Total cost here", editable=True))
        good = conversation.settled(AskResult("replace", "Total cost [[1204.5*2]] USD"))
        self.assertEqual((good.mode, good.text), ("replace", "Total cost 2409 USD"))
        bad = conversation.settled(AskResult("replace", "Total cost [[sum(Cost)]] USD"))
        self.assertEqual((bad.mode, bad.text), ("answer", "Total cost (couldn't calculate) USD"))

    def test_only_a_real_table_is_offered_to_the_model(self):
        self.assertIsNone(read_table("One line, with a comma\nAnother, line\nA third, one, more\nEnd"))
        self.assertNotIn("is a table", hint("Just a sentence."))
        self.assertIn("“Service”, “Usage”, “Unit”, “Cost”, “Cur”", hint(USAGE))


if __name__ == "__main__":
    unittest.main()
